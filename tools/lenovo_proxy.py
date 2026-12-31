"""HTTP / HTTPS (CONNECT) proxy siêu nhẹ bằng Python chuẩn (không cần tải binary bên ngoài, không bị Windows Defender chặn).

Chạy trên máy Lenovo:
  python lenovo_proxy.py --user bigo --password MatKhauCuaBan --port 8888
"""
import argparse
import asyncio
import base64
import secrets


async def pipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
    try:
        while True:
            data = await reader.read(65536)
            if not data:
                break
            writer.write(data)
            await writer.drain()
    except Exception:
        pass
    finally:
        try:
            writer.close()
        except Exception:
            pass


async def handle_client(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, expected_auth: str):
    remote_writer = None
    try:
        raw = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=15)
        lines = raw.decode("latin1").split("\r\n")
        req_line = lines[0].split()
        if len(req_line) < 3:
            writer.close()
            return
        method, target, version = req_line[0], req_line[1], req_line[2]

        headers = {}
        for line in lines[1:]:
            if ":" in line:
                k, v = line.split(":", 1)
                headers[k.strip().lower()] = v.strip()

        if expected_auth:
            auth = headers.get("proxy-authorization", "")
            if auth != expected_auth:
                writer.write(
                    b"HTTP/1.1 407 Proxy Authentication Required\r\n"
                    b'Proxy-Authenticate: Basic realm="bigo-proxy"\r\n'
                    b"Connection: close\r\n\r\n"
                )
                await writer.drain()
                writer.close()
                return

        if method.upper() == "CONNECT":
            host, _, port_s = target.rpartition(":")
            host = host.strip("[]")
            port = int(port_s) if port_s.isdigit() else 443
            remote_reader, remote_writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout=15)
            writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            await writer.drain()
            await asyncio.gather(pipe(reader, remote_writer), pipe(remote_reader, writer))
        else:
            # Plain HTTP proxy request: http://host[:port]/path
            if target.startswith("http://"):
                rest = target[7:]
                hostport, _, path = rest.partition("/")
                path = "/" + path
            else:
                hostport = headers.get("host", "")
                path = target
            if ":" in hostport:
                host, port_s = hostport.rsplit(":", 1)
                port = int(port_s)
            else:
                host, port = hostport, 80
            remote_reader, remote_writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout=15)
            fwd_headers = [f"{method} {path} {version}"]
            for line in lines[1:]:
                if not line:
                    continue
                if line.lower().startswith("proxy-"):
                    continue
                fwd_headers.append(line)
            remote_writer.write(("\r\n".join(fwd_headers) + "\r\n\r\n").encode("latin1"))
            await remote_writer.drain()
            await asyncio.gather(pipe(reader, remote_writer), pipe(remote_reader, writer))
    except Exception:
        try:
            writer.close()
        except Exception:
            pass
    finally:
        if remote_writer:
            try:
                remote_writer.close()
            except Exception:
                pass


async def run_server(host: str, port: int, user: str, password: str):
    expected_auth = ""
    if user or password:
        tok = base64.b64encode(f"{user}:{password}".encode()).decode("ascii")
        expected_auth = f"Basic {tok}"

    server = await asyncio.start_server(lambda r, w: handle_client(r, w, expected_auth), host, port)
    print("=" * 60)
    print(f"  PYTHON HTTP/HTTPS PROXY DANG CHAY TAI: {host}:{port}")
    print("=" * 60)
    print("1. Cloudflare Zero Trust -> Tunnels -> Public Hostname:")
    print(f"   Subdomain: proxy | Domain: tamanhluxury.com | Service: TCP -> localhost:{port}")
    print("2. Gia tri dan vao GitHub Secrets / Colab Secrets:")
    print("   CF_PROXY_HOST = proxy.tamanhluxury.com")
    print(f"   PROXY_URL     = http://{user}:{password}@127.0.0.1:{port}")
    print("=" * 60)
    print("Giu cua so nay mo. Bam Ctrl+C de dung.", flush=True)
    async with server:
        await server.serve_forever()


def main():
    ap = argparse.ArgumentParser(description="HTTP/HTTPS proxy nhẹ bằng Python chuẩn")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8888)
    ap.add_argument("--user", default="bigo")
    ap.add_argument("--password", default="")
    args = ap.parse_args()
    pw = args.password or secrets.token_urlsafe(12)
    try:
        asyncio.run(run_server(args.host, args.port, args.user, pw))
    except KeyboardInterrupt:
        print("\nĐã dừng proxy.")


if __name__ == "__main__":
    main()
