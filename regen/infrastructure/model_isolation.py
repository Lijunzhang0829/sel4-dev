"""OS-isolated model process; host-side CONNECT gateway permits provider TLS only.

The model never receives a host network, Docker socket, project, heaps or logs.
No requests, credentials or tunneled bytes are logged by the gateway.
"""
import base64
import json
import os
import re
from pathlib import Path
import select
import shutil
import socket
import socketserver
import stat
import subprocess
import tempfile
import threading
import time
import urllib.parse
import uuid

PROVIDER_HOSTS = frozenset({'chatgpt.com', 'api.openai.com', 'auth.openai.com'})
PROVIDER_PORTS = frozenset({443})
LOCAL_LOOPBACK_HOSTS = frozenset({'127.0.0.1', 'localhost'})


def transport_root():
    """Return the short, private parent for bind-mounted UNIX sockets."""
    configured=os.environ.get('REGEN_MODEL_TRANSPORT_ROOT')
    parent=(Path(configured) if configured else
            Path('/tmp')/('regen-model-transport-'+str(os.getuid())))
    if not parent.exists() and not parent.is_symlink():
        parent.mkdir(mode=0o700)
    parent=parent.resolve()
    if (not parent.is_absolute() or parent.is_symlink() or not parent.is_dir()
            or parent.stat().st_uid!=os.getuid()
            or stat.S_IMODE(parent.stat().st_mode)!=0o700):
        raise ValueError('model transport root must be an owned mode-0700 directory')
    return parent


def destination(header, provider_hosts=PROVIDER_HOSTS, provider_ports=PROVIDER_PORTS):
    lines = header.decode('ascii').split('\r\n')
    parts = lines[0].split(' ')
    if len(parts)!=3 or parts[0]!='CONNECT' or parts[2] not in ('HTTP/1.0','HTTP/1.1'):
        raise ValueError('only provider TLS CONNECT is allowed')
    host, sep, port = parts[1].rpartition(':')
    if not sep or host not in provider_hosts or not port.isdigit() or int(port) not in provider_ports:
        raise ValueError('destination not allowed')
    return host


def _parse_gateway_request(header, provider_hosts=PROVIDER_HOSTS, provider_ports=PROVIDER_PORTS):
    """Parse either a CONNECT tunnel or a loopback-only plain HTTP proxy request."""
    lines = header.decode('ascii').split('\r\n')
    parts = lines[0].split(' ')
    if len(parts) != 3 or parts[2] not in ('HTTP/1.0', 'HTTP/1.1'):
        raise ValueError('invalid proxy request line')
    method, target, version = parts
    if method == 'CONNECT':
        host, sep, port_str = target.rpartition(':')
        if not sep or host not in provider_hosts or not port_str.isdigit():
            raise ValueError('destination not allowed')
        port = int(port_str)
        if port not in provider_ports:
            raise ValueError('destination not allowed')
        return 'CONNECT', host, port, None

    parsed = urllib.parse.urlparse(target)
    if (parsed.scheme != 'http' or parsed.username or parsed.password
            or parsed.hostname not in LOCAL_LOOPBACK_HOSTS
            or parsed.hostname not in provider_hosts):
        raise ValueError('only provider TLS CONNECT is allowed')
    port = parsed.port or 80
    if port not in provider_ports:
        raise ValueError('destination not allowed')
    path = parsed.path or '/'
    if parsed.query:
        path = f'{path}?{parsed.query}'
    rewritten_lines = [f'{method} {path} {version}'] + lines[1:]
    rewritten = '\r\n'.join(rewritten_lines).encode('ascii')
    return 'HTTP', parsed.hostname, port, rewritten


def headers(sock):
    data=b''
    while b'\r\n\r\n' not in data:
        if len(data)>=8192: raise ValueError('oversize proxy header')
        part=sock.recv(1)
        if not part: raise EOFError()
        data+=part
    return data


def relay(left,right,stopped):
    while not stopped.is_set():
        ready,_,_=select.select([left,right],[],[],.5)
        for src in ready:
            data=src.recv(65536)
            if not data:return
            (right if src is left else left).sendall(data)


class Gateway(socketserver.ThreadingUnixStreamServer):
    daemon_threads=True
    def __init__(self,path,proxy=None,provider_hosts=PROVIDER_HOSTS,provider_ports=PROVIDER_PORTS):
        self.stopped=threading.Event(); self.proxy=urllib.parse.urlparse(proxy) if proxy else None
        self.provider_hosts=frozenset(provider_hosts)
        self.provider_ports=frozenset(int(p) for p in provider_ports)
        if (not self.provider_hosts or any(not isinstance(host,str) or not host
                                          or '/' in host or ':' in host for host in self.provider_hosts)):
            raise ValueError('invalid provider host allowlist')
        if not self.provider_ports or any(p < 1 or p > 65535 for p in self.provider_ports):
            raise ValueError('invalid provider port allowlist')
        if self.proxy and (self.proxy.scheme!='http' or self.proxy.username or self.proxy.password or self.proxy.path not in ('','/')):
            raise ValueError('transport proxy must be an unauthenticated trusted HTTP proxy')
        super().__init__(str(path),Handler)


class Handler(socketserver.BaseRequestHandler):
    def handle(self):
        peer=None
        try:
            self.request.settimeout(15)
            raw_header = headers(self.request)
            mode, host, port, rewritten = _parse_gateway_request(
                raw_header, self.server.provider_hosts, self.server.provider_ports)
            use_proxy = self.server.proxy if host not in LOCAL_LOOPBACK_HOSTS else None
            peer=socket.create_connection((use_proxy.hostname,use_proxy.port or 80) if use_proxy else (host,port),timeout=15)
            if mode == 'CONNECT':
                if use_proxy:
                    peer.sendall(f'CONNECT {host}:{port} HTTP/1.1\r\nHost: {host}:{port}\r\n\r\n'.encode())
                    response=headers(peer)
                    if response.split(b'\r\n',1)[0].split()[1]!=b'200':raise ValueError('transport proxy rejected provider')
                self.request.sendall(b'HTTP/1.1 200 Connection Established\r\n\r\n')
            else:
                peer.sendall(rewritten)
            self.request.settimeout(None);peer.settimeout(None);relay(self.request,peer,self.server.stopped)
        except (ValueError,UnicodeError,EOFError,OSError):
            try:self.request.sendall(b'HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n')
            except OSError:pass
        finally:
            if peer:peer.close()


class ModelIsolation:
    def __init__(self, *, base, client, cwd, home, image, proxy=None,
                 provider_hosts=PROVIDER_HOSTS, provider_ports=PROVIDER_PORTS,
                 environment_file=None):
        if not re.fullmatch(r'sha256:[0-9a-f]{64}', image):
            raise ValueError('model sandbox needs a pinned minimal image digest')
        parent=transport_root()
        self.root=Path(tempfile.mkdtemp(prefix='rm-',dir=parent));self.root.chmod(0o700)
        self.name='regen-model-'+uuid.uuid4().hex
        self.provider_hosts=frozenset(provider_hosts)
        self.provider_ports=frozenset(int(p) for p in provider_ports)
        self.environment_file=Path(environment_file).resolve() if environment_file else None
        self.server=Gateway(self.root/'gateway.sock',proxy,self.provider_hosts,self.provider_ports);self.server_thread=threading.Thread(target=self.server.serve_forever,daemon=True);self.server_thread.start()
        self.stop=threading.Event();self.lease=self.root/'heartbeat';self.lease.touch()
        def heartbeat():
            while not self.stop.wait(1):
                try:self.lease.touch()
                except OSError:return
        self.heartbeat=threading.Thread(target=heartbeat,daemon=True);self.heartbeat.start()
        self.client=Path(client).resolve();self.cwd=Path(cwd).resolve();self.home=Path(home).resolve();self.image=image

    def command(self,logical):
        entry=Path(__file__).with_name('model_isolation_entry.py').resolve()
        uid,gid=os.getuid(),os.getgid()
        container_home = '/codex-home'
        args=['docker','run','--rm','-i','--name',self.name,'--network','none','--read-only',
              '--cap-drop=ALL','--security-opt=no-new-privileges','--pids-limit=128',
              '--memory=2g','--memory-swap=2g','--cpus=2','--user',str(uid)+':'+str(gid),
              '--tmpfs','/tmp:rw,nosuid,nodev,size=268435456',
              '--mount',f'type=bind,src={self.client},dst={self.client},readonly',
              '--mount',f'type=bind,src={self.cwd},dst={self.cwd}',
              '--mount',f'type=bind,src={self.home},dst={container_home}',
              '--mount',f'type=bind,src={self.root},dst=/transport,readonly',
              '--mount',f'type=bind,src={entry},dst=/entry.py,readonly',
              '--workdir',str(self.cwd),'-e','CODEX_HOME='+container_home,'-e','HOME='+container_home,
              '-e','HTTP_PROXY=http://127.0.0.1:17891','-e','HTTPS_PROXY=http://127.0.0.1:17891',
              '-e','ALL_PROXY=http://127.0.0.1:17891','-e','NO_PROXY=','-e','LANG=C.UTF-8',
              self.image,'python3','/entry.py',base64.b64encode(json.dumps(logical).encode()).decode()]
        environment_file=getattr(self,'environment_file',None)
        if environment_file is not None:
            index=args.index(self.image)
            args[index:index]=['--env-file',str(environment_file)]
        host = self.client.with_name('codex-code-mode-host')
        if host.is_file() and not host.is_symlink():
            index = args.index(self.image)
            args[index:index] = ['--mount', f'type=bind,src={host},dst={host},readonly']
        return args

    def evidence(self):
        return {'version':'model-os-isolation-v1','container':self.name,'image':self.image,
                'network':'none','egress_hosts':sorted(self.provider_hosts),'egress_port':443,
                'credential_injection':'private-env-file' if self.environment_file else 'none',
                'filesystem':'minimal-image-client-clean-home-empty-cwd',
                'transport':'private-short-lived-unix-socket','exclusive_os_isolation':True}

    def close(self):
        self.stop.set()
        from regen.checker.native_container import remove_owned
        try:remove_owned(self.name)
        finally:
            self.server.stopped.set();self.server.shutdown();self.server.server_close();self.heartbeat.join(timeout=2);self.server_thread.join(timeout=2)
            shutil.rmtree(self.root)
