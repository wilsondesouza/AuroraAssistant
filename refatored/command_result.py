"""Resultado textual compatível com fala, memória e clientes anteriores."""


class SpokenError(str):
    """A operação falhou: apresentar o erro sem inferi-lo de palavras na resposta."""


class SilentOk(str):
    """
    A operação deu certo e **não deve ser falada**.

    Existe pelo "para": responder "parei" logo depois de a pessoa pedir silêncio seria
    contrariar o pedido. O roteador distingue este caso de uma resposta vazia comum
    (que significa "não é comigo") testando `is not None`.
    """

    def __new__(cls, value: str = "") -> "SilentOk":
        return super().__new__(cls, value or "")
