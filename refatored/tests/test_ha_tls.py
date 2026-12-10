"""CA/servidor descartáveis, sem credenciais reais, sem rede fora de loopback."""
import contextlib
import io
import json
import os
import shutil
import ssl
import subprocess
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from refatored import home_assistant as ha, verificar_tls_ha as diag


@unittest.skipUnless(ha.requests and shutil.which('openssl'), 'Requer requests e openssl')
class TestHATLS(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        d = cls.tmp = Path(temp.name)

        def openssl(*args):
            subprocess.run(['openssl', *args], cwd=d, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

        openssl('req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-days', '2', '-subj', '/CN=Teste Raiz',
                '-addext', 'basicConstraints=critical,CA:TRUE', '-addext', 'keyUsage=critical,keyCertSign,cRLSign', '-keyout', 'raiz.key', '-out', 'raiz.pem')
        for name, subject, issuer, extensions in [
                ('int', 'Teste Intermediaria', 'raiz', 'basicConstraints=critical,CA:TRUE,pathlen:0\nkeyUsage=critical,keyCertSign,cRLSign\n'),
                ('servidor', 'localhost', 'int', 'basicConstraints=CA:FALSE\nextendedKeyUsage=serverAuth\nsubjectAltName=DNS:localhost\n')]:
            (d/'ext').write_text(extensions)
            openssl('req', '-new', '-newkey', 'rsa:2048', '-nodes', '-subj', f'/CN={subject}',
                    '-keyout', name + '.key', '-out', name + '.csr')
            openssl('x509', '-req', '-in', name + '.csr', '-CA', issuer + '.pem', '-CAkey', issuer + '.key',
                    '-CAcreateserial', '-days', '2', '-extfile', 'ext', '-out', name + '.pem')
        (d/'chain.pem').write_bytes((d/'servidor.pem').read_bytes() + (d/'int.pem').read_bytes())

    def start(self, chain='chain.pem'):
        calls = self.calls = []
        outer = self

        class HA(BaseHTTPRequestHandler):
            def do_GET(self):
                auth = self.headers.get('Authorization')
                body = self.rfile.read(int(self.headers.get('content-length', '0')))
                calls.append((self.command, self.path, auth, body))
                if outer.redirect:
                    self.send_response(307)
                    self.send_header('Location', '/fora')
                else:
                    self.send_response(200 if auth else 401)
                self.send_header('Content-Type', 'application/json')
                self.end_headers()
                obj = {'entity_id': 'switch.sala', 'state': 'on'}
                self.wfile.write(json.dumps([obj] if self.path.endswith('/states') else obj).encode())
            do_POST = do_GET
            def log_message(self, *args):
                pass

        self.redirect = False
        server = ThreadingHTTPServer(('127.0.0.1', 0), HA)
        self.addCleanup(server.server_close)
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(self.tmp/chain, self.tmp/'servidor.key')
        server.socket = ctx.wrap_socket(server.socket, server_side=True)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        self.base = f'https://localhost:{server.server_port}'
        def use(patcher):
            patcher.start()
            self.addCleanup(patcher.stop)
        use(patch.multiple(ha, HA_URL=self.base, HA_CA_BUNDLE=str(self.tmp/'raiz.pem'),
                                        HEADERS_HA={'Authorization': 'Bearer teste-local'}))
        use(patch.dict(os.environ, {'NO_PROXY': '*', 'no_proxy': '*', 'REQUESTS_CA_BUNDLE': '', 'CURL_CA_BUNDLE': ''}))
        use(patch.object(ha, 'conversation_memory'))

    cmd = {'domain': 'switch', 'service': 'turn_on', 'entity_id': 'switch.sala'}

    def test_trusts_chain_and_checks_list_single_and_write(self):
        self.start()
        self.assertIn('sala', ha.listar_dispositivos_ligados_ha())
        self.assertIn('acesa', ha.consultar_estado_dispositivo_ha('luz da sala'))
        self.assertTrue(ha.executar_comando_ha(self.cmd)[0])
        self.assertEqual([(m, p) for m, p, _, _ in self.calls], [('GET', '/api/states'), ('GET', '/api/states/switch.sala'), ('POST', '/api/services/switch/turn_on')])
        self.assertTrue(all(auth == 'Bearer teste-local' for _, _, auth, _ in self.calls))
        self.assertEqual(json.loads(self.calls[-1][-1]), {'entity_id': 'switch.sala'})
        # Nenhuma mudança de confiança no requests usado por web/música/TTS.
        with self.assertRaises(ha.requests.exceptions.SSLError):
            ha.requests.get(self.base, timeout=2)

    def test_unknown_ca_wrong_san_and_missing_file_no_authenticated_request(self):
        self.start()
        with patch.object(ha, 'HA_CA_BUNDLE', ''):
            self.assertIn('TLS', ha.listar_dispositivos_ligados_ha())
        with patch.object(ha, 'HA_URL', self.base.replace('localhost', '127.0.0.1')):
            self.assertIn('TLS', ha.consultar_estado_dispositivo_ha('luz da sala'))
            self.assertFalse(ha.executar_comando_ha(self.cmd)[0])
        for invalid in (str(self.tmp/'ausente.pem'), 'False', 'relativo.crt'):
            with patch.object(ha, 'HA_CA_BUNDLE', invalid):
                self.assertIn('HA_CA_BUNDLE', ha.listar_dispositivos_ligados_ha())
        self.assertEqual(self.calls, [])

    def test_server_omits_intermediate(self):
        self.start('servidor.pem')
        self.assertIn('TLS', ha.listar_dispositivos_ligados_ha())
        self.assertEqual(self.calls, [])

    def test_diag_uses_venv_trust_and_never_sends_token_even_with_netrc(self):
        self.start()
        creds = self.tmp/'dummy.netrc'
        creds.write_text('machine localhost login simulado password simulado\n')
        with patch.dict(os.environ, {'NETRC': str(creds)}), contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(diag.main(), 0)
            self.assertIn('401', out.getvalue())
            self.assertNotIn('Bearer', out.getvalue())
        # F4.4: o diagnóstico agora também bate no WebSocket (mesmo servidor de teste).
        self.assertEqual(self.calls[0], ('GET', '/api/', None, b''))
        self.assertTrue(all(auth is None for _, _, auth, _ in self.calls))  # token nunca sai no diagnóstico

    def test_no_redirect_no_automatic_downgrade(self):
        self.start()
        self.redirect = True
        self.assertFalse(ha.executar_comando_ha(self.cmd)[0])
        with patch.object(ha, 'HA_URL', 'http://ha.home'), patch.object(ha, 'HA_CA_BUNDLE', ''):
            self.assertIn('HTTPS', ha.listar_dispositivos_ligados_ha())
        with patch.object(ha, 'HA_URL', 'http://127.0.0.1:8123'):
            self.assertFalse(ha.executar_comando_ha(self.cmd)[0])  # CA informada exige HTTPS até em loopback
            with patch.object(ha, 'HA_CA_BUNDLE', ''):
                self.assertIs(ha._transport_options()['verify'], True)
        self.assertEqual(len(self.calls), 1)


    # ---------------------------------------------------------------- F4.4: WebSocket
    def _handshake(self, contexto):
        """Abre um socket TLS cru contra o servidor de teste com o contexto dado."""
        import socket

        porta = int(self.base.rsplit(':', 1)[1])
        with socket.create_connection(('127.0.0.1', porta), timeout=5) as bruto:
            with contexto.wrap_socket(bruto, server_hostname='localhost') as tls:
                return tls.version()

    def test_websocket_usa_o_mesmo_pem_do_rest(self):
        self.start()
        contexto = ha.ssl_context_ha()
        self.assertIsNotNone(contexto)
        self.assertTrue(contexto.check_hostname)
        self.assertEqual(contexto.verify_mode, ssl.CERT_REQUIRED)
        # A cadeia (raiz própria + intermediária) valida com o PEM do HA...
        self.assertTrue(self._handshake(contexto))
        # ...e o contexto padrão do sistema continua recusando: era esse o bug do WS.
        with self.assertRaises(ssl.SSLError):
            self._handshake(ssl.create_default_context())

    def test_websocket_sslopt_entrega_o_contexto(self):
        self.start()
        opcoes = ha.websocket_sslopt()
        self.assertIn('context', opcoes)
        self.assertIsInstance(opcoes['context'], ssl.SSLContext)

    def test_websocket_em_http_nao_tem_tls(self):
        with patch.object(ha, 'HA_URL', 'http://127.0.0.1:8123'), patch.object(ha, 'HA_CA_BUNDLE', ''):
            self.assertIsNone(ha.ssl_context_ha())
            self.assertEqual(ha.websocket_sslopt(), {})

    def test_websocket_sem_pem_usa_confianca_do_sistema(self):
        self.start()
        with patch.object(ha, 'HA_CA_BUNDLE', ''):
            contexto = ha.ssl_context_ha()
        self.assertIsInstance(contexto, ssl.SSLContext)
        with self.assertRaises(ssl.SSLError):
            self._handshake(contexto)  # self-signed não é confiável sem o PEM

    def test_pem_invalido_falha_cedo_com_mensagem_do_pem(self):
        self.start()
        ruim = self.tmp / 'ruim.pem'
        ruim.write_text('isto não é um certificado', encoding='utf-8')
        with patch.object(ha, 'HA_CA_BUNDLE', str(ruim)):
            with self.assertRaises(ha.HAConfigError) as ctx:
                ha.ssl_context_ha()
        self.assertIn('HA_CA_BUNDLE', str(ctx.exception))


@unittest.skipUnless(ha.requests and shutil.which('openssl'), 'Requer requests e openssl')
class TestWebSocketTLSNoProativo(unittest.TestCase):
    """O laço do `proactive` passa o contexto TLS adiante (era ele que caía)."""

    def test_loop_passa_sslopt_para_o_create_connection(self):
        import threading

        from refatored import proactive as pr

        capturado = {}

        class WSFalso:
            def send(self, *_): pass
            def recv(self): return '{"type":"auth_required"}'
            def close(self): pass

        class ModuloFalso:
            class WebSocketException(Exception):
                pass

            def create_connection(self, *args, **kwargs):
                capturado['args'] = args
                capturado['kwargs'] = kwargs
                raise OSError('parei aqui')

        stop = threading.Event()
        stop.wait = lambda _s=None: (stop.set(), False)[1]

        with patch.object(pr, 'websocket', ModuloFalso()), patch.object(
            pr.home_assistant, 'websocket_url', return_value='wss://ha.local:8123/api/websocket'
        ), patch.object(pr, '_semear_cache', return_value=0), patch.object(
            pr.home_assistant, 'websocket_sslopt', return_value={'context': 'contexto-de-teste'}
        ), self.assertLogs('refatored.proactive', level='WARNING'):
            pr._loop_websocket(stop)

        self.assertEqual(capturado['kwargs']['sslopt'], {'context': 'contexto-de-teste'})
        self.assertEqual(capturado['kwargs']['timeout'], 75)

    def test_erro_de_certificado_vira_dica_no_log_e_no_status(self):
        import threading

        from refatored import proactive as pr

        class ModuloFalso:
            class WebSocketException(Exception):
                pass

            def create_connection(self, *_a, **_k):
                raise OSError(
                    "[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed: "
                    "self-signed certificate in certificate chain (_ssl.c:992)"
                )

        stop = threading.Event()
        stop.wait = lambda _s=None: (stop.set(), False)[1]

        with patch.object(pr, 'websocket', ModuloFalso()), patch.object(
            pr.home_assistant, 'websocket_url', return_value='wss://ha.local:8123/api/websocket'
        ), patch.object(pr, '_semear_cache', return_value=0), patch.object(
            pr.home_assistant, 'websocket_sslopt', return_value={}
        ), self.assertLogs('refatored.proactive', level='WARNING') as logs:
            pr._loop_websocket(stop)

        self.assertIn('HA_CA_BUNDLE', '\n'.join(logs.output))
        self.assertIn('HA_CA_BUNDLE', pr.status()['last_hint'])
        self.assertIn('HA_CA_BUNDLE', pr.status_line())

    def test_sem_erro_de_tls_nao_inventa_dica(self):
        from refatored import proactive as pr

        self.assertIn('recusou', pr._dica_de_conexao('Connection refused'))
        self.assertEqual(pr._dica_de_conexao('algo estranho'), '')


if __name__ == "__main__":
    unittest.main()
