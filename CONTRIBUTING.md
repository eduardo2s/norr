# Contribuindo com o Norr

Contribuições são muito bem-vindas — especialmente novos testes com arquivos reais problemáticos, templates de contratos e melhorias de ergonomia na CLI e no Portal Web.

## Ambiente de desenvolvimento

```bash
uv sync --python 3.12 --extra dev
uv run python examples/generate_mocks.py
uv run python examples/fetch_public_demos.py
uv run pytest -v
```

## Antes de abrir um Pull Request

1. Garanta que `uv run pytest -v` passa 100% (incluindo `tests/test_security.py` e `tests/test_behavioral.py`).
2. Mantenha o princípio **local-first e zero vazamento**: nenhuma funcionalidade do núcleo deve enviar dados do usuário para serviços externos sem ação explícita.
3. Para mudanças no Portal Web (`src/norr/web/templates/index.html`), valide contraste WCAG AA e layout responsivo a partir de `375px`.
