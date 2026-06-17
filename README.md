# Local HTTP Request Capture Server

Zero-dependency local HTTP server for debugging third-party callbacks and webhook requests.

By default, the server saves attachments only and does not save full request details.

Attachments are saved as real files under the project-level `downloads` directory. Supported forms include `multipart/form-data`, raw binary bodies, JSON/base64, form/base64, and data URLs.

## Start

Double-click on Windows:

```text
start_server.bat
```

Or start from PowerShell:

```powershell
python .\server.py
```

Default address:

```text
http://127.0.0.1:8080
```

Uploaded attachments are saved to:

```text
.\downloads
```

Full request details are not saved by default. Enable them with:

```powershell
python .\server.py --save-request-info
```

Then captured request text files are saved to:

```text
.\requests
```

## Options

```powershell
python .\server.py --host 0.0.0.0 --port 9000 --save-request-info --out requests
```

Useful flags:

- `--host`: bind address. Default is `127.0.0.1`; use `0.0.0.0` for LAN access.
- `--port`: bind port. Default is `8080`.
- `--save-request-info`: save full request details as `.txt` files. Default is disabled.
- `--out`: directory for captured request text files when `--save-request-info` is enabled. Default is `requests`.
- `--max-body-bytes`: maximum body bytes to save per request. Default is unlimited.

## Test Requests

GET:

```powershell
curl.exe "http://127.0.0.1:8080/test?a=1"
```

JSON POST:

```powershell
curl.exe -X POST "http://127.0.0.1:8080/webhook" -H "Content-Type: application/json" -d "{\"hello\":\"world\"}"
```

Multipart upload:

```powershell
curl.exe -X POST "http://127.0.0.1:8080/" -F "image=@D:\path\to\image_0.png"
```

This creates files like:

```text
downloads\20260617-151723-448558-000003-POST-root\001-image_0.png
```

If `--save-request-info` is enabled, it also creates a request text file like:

```text
requests\20260617-151723-448558-000003-POST-root.txt
```

Raw binary body:

```powershell
curl.exe -X POST "http://127.0.0.1:8080/upload/image_0.png" -H "Content-Type: image/png" --data-binary "@D:\path\to\image_0.png"
```

JSON base64:

```powershell
curl.exe -X POST "http://127.0.0.1:8080/json" -H "Content-Type: application/json" -d "{\"filename\":\"hello.txt\",\"content_type\":\"text/plain\",\"file_base64\":\"aGVsbG8gZnJvbSBiYXNlNjQ=\"}"
```

JSON data URL:

```powershell
curl.exe -X POST "http://127.0.0.1:8080/data-url" -H "Content-Type: application/json" -d "{\"filename\":\"hello.txt\",\"file\":\"data:text/plain;base64,aGVsbG8gZnJvbSBkYXRhIHVybA==\"}"
```

Form base64:

```powershell
curl.exe -X POST "http://127.0.0.1:8080/form" -H "Content-Type: application/x-www-form-urlencoded" --data-urlencode "filename=hello.txt" --data-urlencode "content_type=text/plain" --data-urlencode "file_base64=aGVsbG8gZnJvbSBmb3Jt"
```

Custom port:

```powershell
python .\server.py --host 0.0.0.0 --port 9000
```

Then:

```powershell
curl.exe "http://127.0.0.1:9000/anything"
```

## Notes

- This tool is for local debugging only.
- It does not provide authentication, HTTPS, database storage, or production hardening.
- `--save-request-info` can record headers and body text, so enable it only when you actually need full request logs.
- Requests without `Content-Length` or `Transfer-Encoding: chunked` are treated as having no body, so the server will not block waiting for an unknown-length stream.
