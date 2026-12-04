// Optional adapter for a paired agentwrap coordinator. Ordinary Codex requests
// keep the upstream path, including its disabled local executor.
use crate::error_code::internal_error;
use codex_app_server_protocol::{
    ClientRequest, ClientResponsePayload, FsCreateDirectoryResponse, FsGetMetadataResponse,
    FsReadDirectoryResponse, FsReadFileResponse, FsRemoveResponse, FsWriteFileResponse,
    JSONRPCErrorError, UserInput,
};
use serde::Serialize;
use serde::de::DeserializeOwned;
use serde_json::{Value, json};
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::net::UnixStream;

const SOCKET: &str = "/run/agentwrap/attachments.sock";
const MAX_FRAME: usize = 128 * 1024 * 1024;

fn attachment_path(path: &str) -> bool {
    path == "/home/agent/.codex/attachments" || path.starts_with("/home/agent/.codex/attachments/")
}

async fn call<T: Serialize, R: DeserializeOwned>(method: &str, params: &T) -> Result<R, JSONRPCErrorError> {
    async fn exchange(frame: Vec<u8>) -> std::io::Result<Value> {
        use std::io::{Error, ErrorKind};
        if frame.len() > MAX_FRAME {
            return Err(Error::new(ErrorKind::InvalidInput, "attachment request too large"));
        }
        let mut socket = UnixStream::connect(SOCKET).await?;
        socket.write_u32(frame.len() as u32).await?;
        socket.write_all(&frame).await?;
        let len = socket.read_u32().await? as usize;
        if len > MAX_FRAME {
            return Err(Error::new(ErrorKind::InvalidData, "attachment response too large"));
        }
        let mut response = vec![0; len];
        socket.read_exact(&mut response).await?;
        Ok(serde_json::from_slice(&response)?)
    }
    let frame = serde_json::to_vec(&json!({"method": method, "params": params}))
        .map_err(|e| internal_error(e.to_string()))?;
    let response = tokio::time::timeout(std::time::Duration::from_secs(90), exchange(frame))
        .await.map_err(|_| internal_error("attachment store timed out"))?
        .map_err(|e| internal_error(format!("attachment store: {e}")))?;
    if let Some(message) = response["error"].as_str() {
        return Err(internal_error(message));
    }
    serde_json::from_value(response["result"].clone()).map_err(|e| internal_error(e.to_string()))
}

pub(crate) async fn route(request: &mut ClientRequest) -> Result<Option<ClientResponsePayload>, JSONRPCErrorError> {
    if std::env::var_os("AGENTWRAP_NATIVE_ATTACHMENTS").is_none() {
        return Ok(None);
    }
    macro_rules! fs {
        ($method:literal, $params:expr, $response:ty) => {
            if attachment_path(&$params.path.as_path().to_string_lossy()) {
                return Ok(Some(call::<_, $response>($method, $params).await?.into()));
            } else {
                return Ok(None);
            }
        };
    }
    let (thread, input) = match request {
        ClientRequest::FsGetMetadata { params, .. } if params.path.as_path().starts_with("/artifacts") => {
            return Ok(Some(call::<_, FsGetMetadataResponse>("export_stat", params).await?.into()));
        }
        ClientRequest::FsReadFile { params, .. } if params.path.as_path().starts_with("/artifacts") => {
            return Ok(Some(call::<_, FsReadFileResponse>("export_read", params).await?.into()));
        }
        ClientRequest::FsCreateDirectory { params, .. }
            if !attachment_path(&params.path.as_path().to_string_lossy()) =>
        {
            // Before sending a turn, Desktop tries to create an optional visualization
            // directory. It skips unavailable optional roots on a filesystem errno.
            return Err(internal_error("EACCES: directory creation outside the agentwrap attachment store is denied"));
        }
        ClientRequest::FsCreateDirectory { params, .. } => fs!("mkdir", params, FsCreateDirectoryResponse),
        ClientRequest::FsWriteFile { params, .. } => fs!("write", params, FsWriteFileResponse),
        ClientRequest::FsReadFile { params, .. } => fs!("read", params, FsReadFileResponse),
        ClientRequest::FsGetMetadata { params, .. } => fs!("stat", params, FsGetMetadataResponse),
        ClientRequest::FsReadDirectory { params, .. } => fs!("list", params, FsReadDirectoryResponse),
        ClientRequest::FsRemove { params, .. } => fs!("remove", params, FsRemoveResponse),
        ClientRequest::TurnStart { params, .. } => (&params.thread_id, &mut params.input),
        ClientRequest::TurnSteer { params, .. } => (&params.thread_id, &mut params.input),
        ClientRequest::ThreadQueueAdd { params, .. } => (&params.thread_id, &mut params.input),
        ClientRequest::ThreadQueueUpdate { params, .. } => (&params.thread_id, &mut params.input),
        _ => return Ok(None),
    };
    // Only send potential file references to the store. Inline images, audio,
    // unrelated prose and other request parameters never cross this socket.
    let mut references = Vec::new();
    for item in input.iter() {
        let text = match item {
            UserInput::Text { text, .. } => text.as_str(),
            UserInput::LocalImage { path, .. } | UserInput::LocalAudio { path } => path.to_str().unwrap_or(""),
            UserInput::Mention { path, .. } => path.as_str(),
            _ => continue,
        };
        if text.contains("/home/agent/.codex/attachments/") {
            references.push(text);
        }
    }
    if references.is_empty() {
        return Ok(None);
    }
    let paths: std::collections::BTreeMap<String, String> =
        call("deliver", &json!({"thread": thread, "references": references})).await?;
    if paths.is_empty() {
        return Ok(None);
    }
    let mut preserve_spans = false;
    for item in input.iter_mut() {
        match item {
            UserInput::LocalImage { path, .. } | UserInput::LocalAudio { path } => {
                if let Some(new) = path.to_str().and_then(|p| paths.get(p)) {
                    *path = new.into();
                }
            }
            UserInput::Mention { path, .. } => {
                if let Some(new) = paths.get(path) {
                    *path = new.clone();
                }
            }
            UserInput::Text { text, text_elements } => {
                if text_elements.is_empty() {
                    // Rewrite in one pass so an attachment name cannot introduce a second match.
                    let original = std::mem::take(text);
                    let mut rest = original.as_str();
                    while let Some((pos, old, new)) = paths.iter().filter_map(|(old, new)| {
                        rest.find(old.as_str()).map(|pos| (pos, old, new))
                    }).min_by_key(|(pos, old, _)| (*pos, std::cmp::Reverse(old.len()))) {
                        text.push_str(&rest[..pos]);
                        text.push_str(new);
                        rest = &rest[pos + old.len()..];
                    }
                    text.push_str(rest);
                } else {
                    preserve_spans = true;
                }
            }
            _ => {}
        }
    }
    // Preserve the composer's original text and byte offsets for rich text.
    if !preserve_spans {
        return Ok(None);
    }
    let mut text = String::from("Open the files attached to this message at the following sandbox paths:");
    for path in paths.values() {
        text.push('\n');
        text.push_str(path);
    }
    input.push(UserInput::Text { text, text_elements: vec![] });
    Ok(None)
}
