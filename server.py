#!/usr/bin/env python3
import argparse
import base64
import binascii
from email import policy
from email.parser import BytesParser
import json
import mimetypes
import re
import sys
import threading
from datetime import datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit


class CaptureServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(
        self,
        server_address,
        handler_class,
        output_dir,
        download_dir,
        max_body_bytes,
        save_request_info,
    ):
        super().__init__(server_address, handler_class)
        self.output_dir = Path(output_dir)
        self.download_dir = Path(download_dir)
        self.max_body_bytes = max_body_bytes
        self.save_request_info = save_request_info
        self._counter = 0
        self._counter_lock = threading.Lock()

    def next_counter(self):
        with self._counter_lock:
            self._counter += 1
            return self._counter


class RequestCaptureHandler(BaseHTTPRequestHandler):
    server_version = "LocalRequestCapture/1.0"
    protocol_version = "HTTP/1.1"

    def handle_one_request(self):
        try:
            self.raw_requestline = self.rfile.readline(65537)
            if len(self.raw_requestline) > 65536:
                self.requestline = ""
                self.request_version = ""
                self.command = ""
                self.send_error(HTTPStatus.REQUEST_URI_TOO_LONG)
                return
            if not self.raw_requestline:
                self.close_connection = True
                return
            if not self.parse_request():
                return
            self.capture_request()
            self.wfile.flush()
        except TimeoutError:
            self.log_error("Request timed out: %r", self.client_address)
            self.close_connection = True

    def capture_request(self):
        received_at = datetime.now().astimezone()
        body, body_meta = self.read_body()
        capture_stem = self.build_capture_stem(received_at)

        attachment_results = []
        attachment_note = ""
        if body_meta.get("truncated"):
            attachment_note = "Skipped because request body was truncated by --max-body-bytes."
        else:
            attachment_results = save_attachments(
                body=body,
                headers=self.headers,
                download_dir=self.server.download_dir,
                capture_stem=capture_stem,
                request_path=self.path,
            )

        saved_path = None
        if self.server.save_request_info:
            saved_path = self.write_request_info(
                received_at=received_at,
                body=body,
                body_meta=body_meta,
                capture_stem=capture_stem,
                attachment_results=attachment_results,
                attachment_note=attachment_note,
            )

        response = {
            "ok": True,
            "saved": str(saved_path) if saved_path is not None else None,
            "attachments": [item["saved_path"] for item in attachment_results],
            "request_info_saved": saved_path is not None,
        }
        response_bytes = json.dumps(response, ensure_ascii=False).encode("utf-8")

        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(0 if self.command == "HEAD" else len(response_bytes)))
        self.send_header("Connection", "close" if self.close_connection else "keep-alive")
        if self.command == "OPTIONS":
            self.send_header("Allow", "GET, POST, PUT, PATCH, DELETE, HEAD, OPTIONS")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(response_bytes)

        print(
            f"[{received_at.strftime('%Y-%m-%d %H:%M:%S')}] "
            f"{self.client_address[0]}:{self.client_address[1]} "
            f"{self.command} {self.path} -> "
            f"request_info={saved_path if saved_path is not None else 'disabled'} "
            f"attachments={len(attachment_results)}",
            flush=True,
        )

    def build_capture_stem(self, received_at):
        counter = self.server.next_counter()
        parsed = urlsplit(self.path)
        path_part = parsed.path.strip("/") or "root"
        safe_path = safe_filename_part(path_part)[:80] or "root"
        method = safe_filename_part(self.command or "UNKNOWN")[:24] or "UNKNOWN"
        return f"{received_at.strftime('%Y%m%d-%H%M%S-%f')}-{counter:06d}-{method}-{safe_path}"

    def read_body(self):
        max_body_bytes = self.server.max_body_bytes
        content_length = self.headers.get("Content-Length")
        transfer_encoding = self.headers.get("Transfer-Encoding", "")

        if content_length is not None:
            try:
                expected = int(content_length)
            except ValueError:
                return b"", {
                    "source": "invalid-content-length",
                    "expected_bytes": content_length,
                    "saved_bytes": 0,
                    "truncated": False,
                }

            if expected <= 0:
                return b"", {
                    "source": "content-length",
                    "expected_bytes": expected,
                    "saved_bytes": 0,
                    "truncated": False,
                }

            read_size = expected
            truncated = False
            skipped_bytes = 0
            if max_body_bytes is not None and expected > max_body_bytes:
                read_size = max_body_bytes
                truncated = True
                skipped_bytes = expected - max_body_bytes
                self.close_connection = True

            body = self.rfile.read(read_size)
            return body, {
                "source": "content-length",
                "expected_bytes": expected,
                "saved_bytes": len(body),
                "truncated": truncated,
                "skipped_bytes": skipped_bytes,
            }

        if "chunked" in transfer_encoding.lower():
            body, meta = self.read_chunked_body(max_body_bytes)
            return body, meta

        return b"", {
            "source": "none",
            "expected_bytes": 0,
            "saved_bytes": 0,
            "truncated": False,
        }

    def read_chunked_body(self, max_body_bytes):
        chunks = []
        saved_bytes = 0
        truncated = False

        while True:
            size_line = self.rfile.readline(65537)
            if not size_line:
                self.close_connection = True
                break
            if len(size_line) > 65536:
                self.close_connection = True
                break

            size_token = size_line.split(b";", 1)[0].strip()
            try:
                chunk_size = int(size_token, 16)
            except ValueError:
                self.close_connection = True
                break

            if chunk_size == 0:
                while True:
                    trailer_line = self.rfile.readline(65537)
                    if trailer_line in (b"\r\n", b"\n", b""):
                        break
                break

            allowed = chunk_size
            if max_body_bytes is not None:
                remaining = max_body_bytes - saved_bytes
                if remaining <= 0:
                    truncated = True
                    self.close_connection = True
                    break
                allowed = min(chunk_size, remaining)

            data = self.rfile.read(allowed)
            chunks.append(data)
            saved_bytes += len(data)

            unread = chunk_size - allowed
            if unread:
                truncated = True
                self.close_connection = True
                break

            self.rfile.read(2)

        body = b"".join(chunks)
        return body, {
            "source": "chunked",
            "expected_bytes": "chunked",
            "saved_bytes": len(body),
            "truncated": truncated,
        }

    def write_request_info(
        self,
        received_at,
        body,
        body_meta,
        capture_stem,
        attachment_results,
        attachment_note,
    ):
        output_dir = self.server.output_dir
        output_dir.mkdir(parents=True, exist_ok=True)

        parsed = urlsplit(self.path)
        file_path = output_dir / f"{capture_stem}.txt"

        body_text = body.decode("utf-8", errors="replace")
        sections = [
            "REQUEST CAPTURE",
            "",
            f"Received-At: {received_at.isoformat()}",
            f"Client: {self.client_address[0]}:{self.client_address[1]}",
            f"Method: {self.command}",
            f"Full-Path: {self.path}",
            f"Path: {parsed.path}",
            f"Query: {parsed.query}",
            f"HTTP-Version: {self.request_version}",
            "",
            "HEADERS",
        ]

        for key, value in self.headers.items():
            sections.append(f"{key}: {value}")

        sections.extend(
            [
                "",
                "BODY META",
                f"Read-Source: {body_meta.get('source')}",
                f"Expected-Bytes: {body_meta.get('expected_bytes')}",
                f"Saved-Bytes: {body_meta.get('saved_bytes')}",
                f"Truncated: {body_meta.get('truncated')}",
            ]
        )
        if "skipped_bytes" in body_meta:
            sections.append(f"Skipped-Bytes: {body_meta['skipped_bytes']}")

        if attachment_note:
            sections.extend(["", "ATTACHMENT EXTRACTION", attachment_note])

        if attachment_results:
            sections.extend(["", "ATTACHMENTS"])
            for item in attachment_results:
                sections.append(f"Mode: {item['mode']}")
                sections.append(f"Field-Name: {item['field_name']}")
                sections.append(f"Original-Filename: {item['original_filename']}")
                sections.append(f"Content-Type: {item['content_type']}")
                sections.append(f"Saved-Bytes: {item['saved_bytes']}")
                sections.append(f"Saved-Path: {item['saved_path']}")
                sections.append("")

        sections.extend(["", "BODY TEXT", body_text])

        formatted_json = format_json_if_possible(body)
        if formatted_json is not None:
            sections.extend(["", "FORMATTED JSON", formatted_json])

        file_path.write_text("\n".join(sections) + "\n", encoding="utf-8")
        return file_path

    def log_message(self, format, *args):
        return


def safe_filename_part(value):
    value = re.sub(r"[^A-Za-z0-9._-]+", "_", value)
    return value.strip("._-")


BASE64_FIELD_HINTS = (
    "file",
    "image",
    "attachment",
    "base64",
    "b64",
    "content",
    "bytes",
    "data",
)
FILENAME_FIELD_HINTS = ("filename", "file_name", "name")
CONTENT_TYPE_FIELD_HINTS = ("content_type", "content-type", "mime", "mime_type", "type")
DATA_URL_RE = re.compile(
    r"data:([^;,\s]+)?(?:;[^,]*)?;base64,([A-Za-z0-9+/=_-]+)",
    re.IGNORECASE,
)
MIN_HINTED_BASE64_CHARS = 80


def safe_original_filename(filename):
    filename = Path(filename).name
    filename = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", filename)
    filename = filename.strip(" ._")
    return filename or "attachment.bin"


def content_type_base(content_type):
    return (content_type or "").split(";", 1)[0].strip().lower()


def extension_for_content_type(content_type):
    base = content_type_base(content_type)
    if not base:
        return ".bin"
    if base == "image/jpeg":
        return ".jpg"
    extension = mimetypes.guess_extension(base)
    return extension or ".bin"


def ensure_extension(filename, content_type):
    path = Path(filename)
    if path.suffix:
        return filename
    return filename + extension_for_content_type(content_type)


def parse_content_disposition_filename(value):
    if not value:
        return ""
    match = re.search(r'filename\*=(?:UTF-8\'\')?([^;\r\n]+)', value, re.IGNORECASE)
    if match:
        return unquote(match.group(1).strip().strip('"'))
    match = re.search(r'filename=("[^"]+"|[^;\r\n]+)', value, re.IGNORECASE)
    if match:
        return match.group(1).strip().strip('"')
    return ""


def filename_from_request_path(request_path):
    parsed = urlsplit(request_path)
    candidate = unquote(Path(parsed.path).name)
    if "." in candidate:
        return candidate
    return ""


def is_raw_binary_content_type(content_type):
    base = content_type_base(content_type)
    if base.startswith(("image/", "audio/", "video/")):
        return True
    return base in {
        "application/octet-stream",
        "application/pdf",
        "application/zip",
        "application/x-zip-compressed",
        "application/gzip",
        "application/x-gzip",
        "application/x-tar",
        "application/x-7z-compressed",
        "application/msword",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "application/vnd.ms-excel",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "application/vnd.ms-powerpoint",
        "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    }


def save_attachment_bytes(
    saved,
    download_dir,
    capture_stem,
    payload,
    filename,
    content_type,
    mode,
    field_name="",
):
    if not payload:
        return

    attachment_dir = download_dir / capture_stem
    attachment_index = len(saved) + 1
    original_filename = filename or "attachment" + extension_for_content_type(content_type)
    safe_name = ensure_extension(safe_original_filename(original_filename), content_type)
    saved_name = f"{attachment_index:03d}-{safe_name}"
    saved_path = attachment_dir / saved_name
    saved_path.parent.mkdir(parents=True, exist_ok=True)
    saved_path.write_bytes(payload)

    saved.append(
        {
            "mode": mode,
            "field_name": field_name,
            "original_filename": original_filename,
            "content_type": content_type or "application/octet-stream",
            "saved_bytes": len(payload),
            "saved_path": str(saved_path),
        }
    )


def save_attachments(body, headers, download_dir, capture_stem, request_path):
    saved = []
    save_multipart_attachments(body, headers, download_dir, capture_stem, saved)
    if saved:
        return saved

    save_raw_body_attachment(body, headers, download_dir, capture_stem, request_path, saved)
    if saved:
        return saved

    save_json_base64_attachments(body, headers, download_dir, capture_stem, saved)
    if saved:
        return saved

    save_form_base64_attachments(body, headers, download_dir, capture_stem, saved)
    if saved:
        return saved

    save_text_data_url_attachments(body, headers, download_dir, capture_stem, saved)
    return saved


def save_multipart_attachments(body, headers, download_dir, capture_stem, saved):
    content_type = headers.get("Content-Type", "")
    if "multipart/form-data" not in content_type.lower():
        return

    raw_message = (
        f"Content-Type: {content_type}\r\n"
        "MIME-Version: 1.0\r\n"
        "\r\n"
    ).encode("utf-8") + body

    try:
        message = BytesParser(policy=policy.default).parsebytes(raw_message)
    except Exception:
        return

    if not message.is_multipart():
        return

    for part in message.iter_parts():
        filename = part.get_filename()
        if not filename:
            continue

        payload = part.get_payload(decode=True)
        if payload is None:
            continue

        field_name = part.get_param("name", header="Content-Disposition") or ""
        save_attachment_bytes(
            saved=saved,
            download_dir=download_dir,
            capture_stem=capture_stem,
            payload=payload,
            filename=filename,
            content_type=part.get_content_type(),
            mode="multipart",
            field_name=field_name,
        )


def save_raw_body_attachment(body, headers, download_dir, capture_stem, request_path, saved):
    if not body:
        return
    content_type = headers.get("Content-Type", "")
    if not is_raw_binary_content_type(content_type):
        return

    filename = parse_content_disposition_filename(headers.get("Content-Disposition"))
    if not filename:
        filename = filename_from_request_path(request_path)
    if not filename:
        filename = "body" + extension_for_content_type(content_type)

    save_attachment_bytes(
        saved=saved,
        download_dir=download_dir,
        capture_stem=capture_stem,
        payload=body,
        filename=filename,
        content_type=content_type_base(content_type) or "application/octet-stream",
        mode="raw-body",
    )


def save_json_base64_attachments(body, headers, download_dir, capture_stem, saved):
    if content_type_base(headers.get("Content-Type")) != "application/json":
        return
    try:
        payload = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return
    scan_json_value(payload, "", None, download_dir, capture_stem, saved)


def scan_json_value(value, path, parent, download_dir, capture_stem, saved):
    if isinstance(value, dict):
        for key, child in value.items():
            child_path = f"{path}.{key}" if path else str(key)
            scan_json_value(child, child_path, value, download_dir, capture_stem, saved)
    elif isinstance(value, list):
        for index, child in enumerate(value):
            child_path = f"{path}[{index}]"
            scan_json_value(child, child_path, None, download_dir, capture_stem, saved)
    elif isinstance(value, str):
        filename, content_type = metadata_from_mapping(parent)
        save_base64_string_if_attachment(
            value=value,
            field_name=path,
            mode="json-base64",
            filename=filename,
            content_type=content_type,
            download_dir=download_dir,
            capture_stem=capture_stem,
            saved=saved,
        )


def metadata_from_mapping(mapping):
    if not isinstance(mapping, dict):
        return "", ""

    lowered = {str(key).lower(): value for key, value in mapping.items() if isinstance(value, str)}
    filename = ""
    content_type = ""

    for key in FILENAME_FIELD_HINTS:
        if key in lowered:
            filename = lowered[key]
            break
    for key in CONTENT_TYPE_FIELD_HINTS:
        if key in lowered and "/" in lowered[key]:
            content_type = lowered[key]
            break

    return filename, content_type


def save_form_base64_attachments(body, headers, download_dir, capture_stem, saved):
    if content_type_base(headers.get("Content-Type")) != "application/x-www-form-urlencoded":
        return
    try:
        form = parse_qs(body.decode("utf-8"), keep_blank_values=True)
    except UnicodeDecodeError:
        return

    flattened = {key: values[-1] for key, values in form.items() if values}
    filename, content_type = metadata_from_mapping(flattened)

    for key, values in form.items():
        for value in values:
            save_base64_string_if_attachment(
                value=value,
                field_name=key,
                mode="form-base64",
                filename=filename,
                content_type=content_type,
                download_dir=download_dir,
                capture_stem=capture_stem,
                saved=saved,
            )


def save_text_data_url_attachments(body, headers, download_dir, capture_stem, saved):
    base = content_type_base(headers.get("Content-Type"))
    if base and not base.startswith("text/"):
        return
    try:
        text = body.decode("utf-8")
    except UnicodeDecodeError:
        return
    for index, match in enumerate(DATA_URL_RE.finditer(text), start=1):
        content_type = match.group(1) or "application/octet-stream"
        decoded = decode_base64(match.group(2))
        if decoded is None:
            continue
        filename = f"data-url-{index}{extension_for_content_type(content_type)}"
        save_attachment_bytes(
            saved=saved,
            download_dir=download_dir,
            capture_stem=capture_stem,
            payload=decoded,
            filename=filename,
            content_type=content_type,
            mode="data-url",
            field_name=f"data-url[{index}]",
        )


def save_base64_string_if_attachment(
    value,
    field_name,
    mode,
    filename,
    content_type,
    download_dir,
    capture_stem,
    saved,
):
    data_url = DATA_URL_RE.fullmatch(value.strip())
    if data_url:
        detected_content_type = data_url.group(1) or content_type or "application/octet-stream"
        decoded = decode_base64(data_url.group(2))
        if decoded is None:
            return
        target_name = filename or field_name_filename(field_name, detected_content_type)
        save_attachment_bytes(
            saved=saved,
            download_dir=download_dir,
            capture_stem=capture_stem,
            payload=decoded,
            filename=target_name,
            content_type=detected_content_type,
            mode=mode if mode != "form-base64" else "form-base64",
            field_name=field_name,
        )
        return

    if not has_base64_field_hint(field_name):
        return
    stripped = re.sub(r"\s+", "", value)
    if len(stripped) < MIN_HINTED_BASE64_CHARS:
        return

    decoded = decode_base64(stripped)
    if decoded is None:
        return

    target_content_type = content_type or "application/octet-stream"
    target_name = filename or field_name_filename(field_name, target_content_type)
    save_attachment_bytes(
        saved=saved,
        download_dir=download_dir,
        capture_stem=capture_stem,
        payload=decoded,
        filename=target_name,
        content_type=target_content_type,
        mode=mode,
        field_name=field_name,
    )


def has_base64_field_hint(field_name):
    lowered = field_name.lower()
    return any(hint in lowered for hint in BASE64_FIELD_HINTS)


def field_name_filename(field_name, content_type):
    base = safe_filename_part(field_name.replace("[", "_").replace("]", "")) or "attachment"
    return base + extension_for_content_type(content_type)


def decode_base64(value):
    compact = re.sub(r"\s+", "", value)
    compact += "=" * ((4 - len(compact) % 4) % 4)
    try:
        return base64.b64decode(compact, validate=True)
    except (binascii.Error, ValueError):
        try:
            return base64.urlsafe_b64decode(compact)
        except (binascii.Error, ValueError):
            return None


def format_json_if_possible(body):
    stripped = body.strip()
    if not stripped or stripped[:1] not in (b"{", b"["):
        return None
    try:
        parsed = json.loads(stripped.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    return json.dumps(parsed, ensure_ascii=False, indent=2, sort_keys=True)


def parse_args(argv):
    parser = argparse.ArgumentParser(
        description="Capture any local HTTP request and save each request as a text file."
    )
    parser.add_argument("--host", default="127.0.0.1", help="Host to bind. Use 0.0.0.0 for LAN access.")
    parser.add_argument("--port", type=int, default=8080, help="Port to bind.")
    parser.add_argument(
        "--save-request-info",
        action="store_true",
        help="Save full request details as text files. Default: disabled.",
    )
    parser.add_argument(
        "--out",
        default="requests",
        help="Directory for captured request text files when --save-request-info is enabled.",
    )
    parser.add_argument(
        "--max-body-bytes",
        type=int,
        default=None,
        help="Maximum request body bytes to save per request. Default: unlimited.",
    )
    args = parser.parse_args(argv)

    if args.port < 1 or args.port > 65535:
        parser.error("--port must be between 1 and 65535")
    if args.max_body_bytes is not None and args.max_body_bytes < 0:
        parser.error("--max-body-bytes must be zero or greater")

    return args


def main(argv=None):
    args = parse_args(argv if argv is not None else sys.argv[1:])
    output_dir = Path(args.out)
    download_dir = Path(__file__).resolve().parent / "downloads"
    try:
        if args.save_request_info:
            output_dir.mkdir(parents=True, exist_ok=True)
        download_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        print(f"Cannot create output directory: {exc}", file=sys.stderr)
        return 1

    server = CaptureServer(
        (args.host, args.port),
        RequestCaptureHandler,
        output_dir=output_dir,
        download_dir=download_dir,
        max_body_bytes=args.max_body_bytes,
        save_request_info=args.save_request_info,
    )

    print(f"Listening on http://{args.host}:{args.port}", flush=True)
    if args.save_request_info:
        print(f"Saving request info to {output_dir.resolve()}", flush=True)
    else:
        print("Request info saving is disabled. Use --save-request-info to enable it.", flush=True)
    print(f"Saving attachments to {download_dir.resolve()}", flush=True)
    print("Press Ctrl+C to stop.", flush=True)

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping.", flush=True)
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
