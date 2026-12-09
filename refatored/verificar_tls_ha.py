"""
Diagnóstico TLS do Home Assistant — REST **e** WebSocket com a confiança do serviço.

Execute da raiz do projeto, com o Python do serviço (venv):

    python3 -m refatored.verificar_tls_ha

Existe porque uma assimetria entre os dois clientes passava batido: o REST usava
`verify=HA_CA_BUNDLE` e o WebSocket usava a loja do sistema. Com certificado self-signed
(ou CA própria), o REST respondia e o WebSocket caía com CERTIFICATE_VERIFY_FAILED —
só o log de reconexão mostrava o problema.

O diagnóstico não imprime token, corpo de resposta nem cabeçalhos.
"""
import json
import shutil
import ssl
import subprocess
import sys
from urllib.parse import urlsplit

from refatored import home_assistant as ha


def _cadeia_do_servidor() -> None:
    """
    Mostra o Subject/Issuer do certificado que o HA apresenta, **sem** validar.

    Isso não envia token nenhum — só lê o certificado público do servidor. Serve para
    responder a pergunta que sempre aparece quando o PEM está errado: "que CA eu preciso
    exportar do Home Assistant?". O `Issuer` impresso é o que deve estar em HA_CA_BUNDLE.
    """
    if not shutil.which('openssl'):
        print('CERT  : openssl não instalado; não consigo inspecionar a cadeia do servidor.')
        return
    uri = urlsplit(ha.HA_URL)
    host = uri.hostname
    porta = uri.port or 443
    contexto = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    contexto.check_hostname = False
    contexto.verify_mode = ssl.CERT_NONE
    try:
        with ssl.create_connection((host, porta), timeout=5) as bruto:  # type: ignore[attr-defined]
            with contexto.wrap_socket(bruto, server_hostname=host) as tls:
                pem = ssl.DER_cert_to_PEM_cert(tls.getpeercert(binary_form=True))
    except Exception as exc:  # noqa: BLE001
        print('CERT  : não consegui ler o certificado do servidor:', ha.sanitize_for_log(str(exc)))
        return

    try:
        saida = subprocess.run(
            ['openssl', 'x509', '-noout', '-subject', '-issuer', '-dates'],
            input=pem, capture_output=True, text=True, timeout=10,
        ).stdout
    except Exception as exc:  # noqa: BLE001
        print('CERT  : openssl falhou ao ler o certificado:', ha.sanitize_for_log(str(exc)))
        return

    print('CERT  : certificado apresentado pelo HA (não validado):')
    for linha in (saida or '').splitlines():
        if linha.strip():
            print('        ', linha.strip())
    print('        → o PEM em HA_CA_BUNDLE deve ser o certificado do "issuer" acima.')


def _checar_rest() -> int:
    options = ha._transport_options(authenticated=False)
    print('REST  :', ha.HA_URL + '/api/')
    with ha.requests.get(ha.HA_URL + '/api/', stream=True, **options) as response:
        code = response.status_code
    print(f'REST  : TLS validado. GET /api/ sem autenticação: HTTP {code}.')
    if code in (401, 403):
        print('REST  : recusa de acesso esperada sem credencial.')
    elif code != 200:
        print('REST  : confira rota/proxy do HA. Um status HTTP não é erro de certificado.')
    return 0


def _checar_websocket() -> int:
    try:
        import websocket  # type: ignore
    except Exception:
        print('WS    : websocket-client não instalado no venv — checagem ignorada.')
        print('        (pip install "websocket-client>=1.7")')
        return 2

    url = ha.websocket_url()
    if not url:
        print('WS    : HA_URL sem host/porta utilizáveis.')
        return 1

    opcoes = ha.websocket_sslopt()
    print('WS    :', url)
    print('WS    : TLS =', 'contexto do HA (HA_CA_BUNDLE)' if opcoes else 'sem TLS (http)')

    try:
        ws = websocket.create_connection(url, timeout=15, sslopt=opcoes)
    except Exception as exc:  # noqa: BLE001 — o diagnóstico precisa continuar vivo
        texto = ha.sanitize_for_log(str(exc))
        if "Handshake status" in texto or "Handshake status" in str(exc):
            # Receber um HTTP de verdade significa que o TLS passou: a cadeia validou.
            print('WS    : TLS validado; o endpoint respondeu HTTP em vez de WebSocket.')
            print('        (num HA real a resposta é 101 Switching Protocols)')
            return 2
        if "CERTIFICATE_VERIFY_FAILED" in texto.upper() or "certificate verify failed" in texto.lower():
            print('WS    : FALHOU a validação TLS — é este o erro que derruba os avisos proativos.')
            print('        Confira HA_CA_BUNDLE (PEM da CA que assinou o HA) e o nome em HA_URL.')
            print('        Detalhe:', texto)
            return 3
        print('WS    : não conectou —', texto)
        return 3

    try:
        abertura = json.loads(ws.recv())
        if not isinstance(abertura, dict) or abertura.get('type') != 'auth_required':
            print('WS    : protocolo inesperado na abertura.')
            return 1
        if not ha.HEADERS_HA.get('Authorization', '').lower().startswith('bearer '):
            print('WS    : TLS e handshake ok (sem token no ambiente para testar login).')
            return 0
        token = ha.HEADERS_HA['Authorization'].split(' ', 1)[1]
        ws.send(json.dumps({'type': 'auth', 'access_token': token}))
        resposta = json.loads(ws.recv())
    finally:
        try:
            ws.close()
        except Exception:  # noqa: BLE001
            pass

    if isinstance(resposta, dict) and resposta.get('type') == 'auth_ok':
        print('WS    : TLS e autenticação ok — os avisos proativos vão receber eventos.')
        return 0
    print('WS    : TLS ok, mas o token foi recusado pelo HA (confira HA_TOKEN).')
    return 1


def main() -> int:
    if ha.requests is None:
        print('requests ausente: use o interpretador do auroraassistant.service.')
        return 2
    if urlsplit(ha.HA_URL).scheme != 'https':
        print('HA_URL não é HTTPS. Diagnóstico interrompido antes da conexão.')
        return 2

    print('Verificando o nome e a cadeia TLS com a MESMA confiança do serviço.')
    print('CA    :', ha.HA_CA_BUNDLE or 'confiança padrão do sistema')

    try:
        rest = _checar_rest()
        ws = _checar_websocket()
        if rest:
            return rest
        return 1 if ws == 3 else 0
    except ha.HAConfigError as exc:
        print('CONFIG:', exc)
    except ha.requests.exceptions.SSLError as exc:
        print('TLS   : erro no REST; confira a CA, as intermediárias do servidor, o SAN e o relógio.')
        print('        ', ha.sanitize_for_log(str(exc)))
        _cadeia_do_servidor()
    except (ha.requests.exceptions.RequestException, OSError, ValueError) as exc:
        print(f'REDE  : falha de conexão ou de configuração ({type(exc).__name__}).')
        print('        ', ha.sanitize_for_log(str(exc)))
    return 1


if __name__ == '__main__':
    sys.exit(main())
