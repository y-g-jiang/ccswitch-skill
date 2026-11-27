#!/usr/bin/env python3
"""codex_router.py — 本地 OpenAI 兼容路由：按模型名把 Codex 的请求分发给不同中转。

为什么需要它
------------
Codex 一个 provider 只能配一个 base_url，而中转/官方往往各用各的 key 和模型名。
把 base_url 指到本路由（http://127.0.0.1:8790/v1），由路由决定"这个模型名该发给谁"：

    gemini*                -> Google 渠道（例如 moyuu 的 gemini key）
    gpt-6-luna / gpt-6-instant -> 改写成 gemini-4-neon（给桌面端当"谷歌开关"用）
    其它（gpt-* 等）        -> GPT 渠道（另一个 key）

同时它还能：
  * 对 429/500/502/503/504 和连接错误做重试（中转的渠道是间歇性的）
  * 对外提供合并后的 /v1/models 目录，供桌面端模型菜单读取
  * 每次请求写一行日志（模型 -> 哪条路由 -> 状态码 -> 耗时），用来核实"到底走了谁"

用法
----
1. 复制 router_config.example.json 为 router_config.json，填上自己的 base/key。
2. python codex_router.py
3. Codex 配置：

    [model_providers.custom]
    name = "OpenAI"                                  # 必须是这个，桌面端才显示内置模型表
    base_url = "http://127.0.0.1:8790/v1"
    model_catalog_url = "http://127.0.0.1:8790/v1/models"
    wire_api = "responses"
    requires_openai_auth = true

注意：如果本机装了 Clash 等系统代理，务必让 127.0.0.0/8 直连，
否则应用访问本路由会被代理到远端节点，报 `502 Bad Gateway: Unknown error`。
Clash Verge 可在 Merge 配置里加：

    prepend-rules:
      - IP-CIDR,127.0.0.0/8,DIRECT,no-resolve
"""
import json
import os
import socket
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
CONFIG_PATH = Path(os.environ.get('ROUTER_CONFIG') or (HERE / 'router_config.json'))
LOG_PATH = Path(os.environ.get('ROUTER_LOG') or (HERE / 'router_log.txt'))

DEFAULT_CONFIG = {
    "listen": "127.0.0.1:8790",
    "routes": [
        {"match": ["gemini"], "base": "https://relay.example.com/v1",
         "key": "sk-REPLACE_ME_GEMINI", "name": "relay-gemini",
         "models": ["gemini-4-neon"]},
        {"match": ["*"], "base": "https://relay.example.com/v1",
         "key": "sk-REPLACE_ME_GPT", "name": "relay-gpt",
         "models": ["gpt-6.1-sol"]}
    ]
}


def load_config():
    if CONFIG_PATH.exists():
        return json.loads(CONFIG_PATH.read_text(encoding='utf-8'))
    CONFIG_PATH.write_text(json.dumps(DEFAULT_CONFIG, ensure_ascii=False, indent=2), encoding='utf-8')
    print('已生成模板配置:', CONFIG_PATH, '— 填好 base/key 再重启')
    return DEFAULT_CONFIG


def log(line):
    try:
        with LOG_PATH.open('a', encoding='utf-8') as f:
            f.write('%s %s\n' % (time.strftime('%m-%d %H:%M:%S'), line))
    except Exception:
        pass


class Handler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'
    cfg = None

    def log_message(self, fmt, *args):
        pass

    # ---------------- routing ----------------
    def pick_route(self, model):
        for r in self.cfg['routes']:
            for pat in r['match']:
                if pat == '*' or str(model).lower().startswith(pat.lower()):
                    return r
        return self.cfg['routes'][-1]

    def upstream_url(self, route, path):
        base = route['base'].rstrip('/')
        p = path.split('?')[0]
        if p.startswith('/v1'):
            p = p[3:]
        if not p.startswith('/'):
            p = '/' + p
        return base + p

    # ---------------- GET /v1/models ----------------
    def do_GET(self):
        if not self.path.split('?')[0].rstrip('/').endswith('/models'):
            self.send_error(404, 'not found')
            return
        merged, seen = [], set()
        for r in self.cfg['routes']:
            if r.get('as') and not r.get('models'):
                continue  # 别名路由不对外暴露上游模型
            ids = list(r.get('models') or [])
            if not ids:
                try:
                    req = urllib.request.Request(r['base'].rstrip('/') + '/models',
                                                 headers={'Authorization': 'Bearer ' + r['key'],
                                                          'Accept': 'application/json'})
                    data = json.loads(urllib.request.urlopen(req, timeout=20).read().decode())
                    ids = [m.get('id') for m in (data.get('data') or data.get('models') or [])]
                except Exception as e:
                    log('models %s FAILED %r' % (r['name'], e))
            for mid in ids:
                if mid and mid not in seen:
                    seen.add(mid)
                    merged.append({'id': mid, 'object': 'model', 'created': 1760000000,
                                   'owned_by': r['name'], 'root': mid,
                                   'permission': [], 'parent': None})
        body = json.dumps({'object': 'list', 'data': merged}).encode()
        log('GET models ua=%s -> %d' % ((self.headers.get('User-Agent') or '-')[:32], len(merged)))
        self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    # ---------------- POST passthrough ----------------
    def do_POST(self):
        length = int(self.headers.get('Content-Length') or 0)
        raw = self.rfile.read(length) if length else b''
        try:
            payload = json.loads(raw or b'{}')
        except Exception:
            payload = {}

        model = payload.get('model') or 'unknown'
        route = self.pick_route(model)
        if route.get('as') and model != route['as']:
            payload['model'] = route['as']
            raw = json.dumps(payload).encode()
            model = route['as']
        url = self.upstream_url(route, self.path)

        headers = {}
        for h in ('Accept', 'Content-Type', 'session_id', 'originator', 'User-Agent',
                  'OpenAI-Beta', 'conversation_id', 'x-stainless-arch', 'x-stainless-os'):
            if self.headers.get(h):
                headers[h] = self.headers.get(h)
        headers['Authorization'] = 'Bearer ' + route['key']
        headers.setdefault('Content-Type', 'application/json')

        t0 = time.time()
        attempts, max_attempts, resp, last_err = 0, 4, None, None
        while attempts < max_attempts:
            attempts += 1
            req = urllib.request.Request(url, data=raw, method='POST', headers=headers)
            try:
                resp = urllib.request.urlopen(req, timeout=600)
                break
            except urllib.error.HTTPError as e:
                body = e.read()
                retryable = e.code in (429, 500, 502, 503, 504)
                log('POST %-26s -> %-12s try%d HTTP %s %dms %s' % (
                    model, route['name'], attempts, e.code, (time.time() - t0) * 1000,
                    body[:140].decode('utf-8', 'ignore').replace('\n', ' ')))
                if retryable and attempts < max_attempts:
                    time.sleep(1.5 * attempts)
                    continue
                self.send_response(e.code)
                self.send_header('Content-Type', e.headers.get('Content-Type', 'application/json'))
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            except Exception as e:
                last_err = e
                log('POST %-26s -> %-12s try%d ERR %r' % (model, route['name'], attempts, e))
                if attempts < max_attempts:
                    time.sleep(1.5 * attempts)
                    continue

        if resp is None:
            body = json.dumps({'error': {'message': 'upstream unavailable after %d attempts' % attempts,
                                         'type': 'router_error'}}).encode()
            log('POST %-26s -> %-12s GAVE UP %r' % (model, route['name'], last_err))
            self.send_response(502)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        self.send_response(resp.status)
        self.send_header('Content-Type', resp.headers.get('Content-Type', 'text/event-stream'))
        self.send_header('Cache-Control', 'no-cache')
        self.send_header('Transfer-Encoding', 'chunked')
        self.end_headers()

        chunks = 0
        try:
            while True:
                buf = resp.read(4096)
                if not buf:
                    break
                self.wfile.write(b'%X\r\n' % len(buf))
                self.wfile.write(buf)
                self.wfile.write(b'\r\n')
                self.wfile.flush()
                chunks += 1
            self.wfile.write(b'0\r\n\r\n')
            self.wfile.flush()
        except Exception as e:
            log('POST %-26s stream broken %r' % (model, e))
        log('POST %-26s -> %-12s HTTP %s %dms chunks=%d' % (
            model, route['name'], resp.status, (time.time() - t0) * 1000, chunks))


def main():
    cfg = load_config()
    Handler.cfg = cfg
    host, port = cfg.get('listen', '127.0.0.1:8790').split(':')
    port = int(port)
    try:
        s = socket.create_connection((host, port), timeout=1)
        s.close()
        print('端口 %s:%d 已被占用，可能已经在运行' % (host, port))
        return 1
    except OSError:
        pass
    srv = ThreadingHTTPServer((host, port), Handler)
    srv.daemon_threads = True
    log('router started on %s:%d' % (host, port))
    print('router listening on http://%s:%d  (log: %s)' % (host, port, LOG_PATH))
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
