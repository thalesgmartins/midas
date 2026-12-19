"""Abstração de provedor de IA (colab-manager OpenAI-compatible + fallback Gemini)."""

from __future__ import annotations

import logging
import re
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from urllib.parse import urlparse, urlunparse

import httpx
import orjson

from app.core import config

logger = logging.getLogger(__name__)

_LOCAL_HOSTS = frozenset({"127.0.0.1", "localhost", "0.0.0.0"})
_THINK_RE = re.compile(r"<think>.*?</think>", flags=re.IGNORECASE | re.DOTALL)
_FENCE_START_RE = re.compile(r"^```(?:json)?\s*", flags=re.IGNORECASE)
_FENCE_END_RE = re.compile(r"\s*```$")


@dataclass(frozen=True)
class AIResponse:
    """Resposta textual gerada pelo provedor de IA ativo."""

    text: str
    provider: str
    model: str


@dataclass(frozen=True)
class AIJsonResponse:
    """Resposta JSON estruturada gerada pelo provedor de IA ativo."""

    data: dict[str, object]
    provider: str
    model: str


def is_ai_enabled() -> bool:
    """Indica se ao menos um provedor de IA (colab-manager ou Gemini) está ativo.

    Returns:
        ``True`` quando ``COLAB_MANAGER_URL`` ou ``GEMINI_API_KEY`` estão definidos.
    """
    return bool(config.COLAB_MANAGER_URL.strip() or config.GEMINI_API_KEY.strip())


def resolve_llm_base_url(
    openai_base_url: str,
    manager_url: str,
    override_url: str = "",
) -> str:
    """Resolve a URL base OpenAI-compatible para chamadas de inferência.

    Quando ``override_url`` é informado, retorna-o diretamente. Caso contrário,
    se ``openai_base_url`` apontar para ``127.0.0.1``/``localhost`` e
    ``manager_url`` usar um host não local (ex.: serviço em Docker Swarm),
    reescreve o hostname mantendo esquema, porta e caminho originais.

    Args:
        openai_base_url: URL retornada pelo endpoint de start do ``colab-manager``.
        manager_url: URL base configurada em ``COLAB_MANAGER_URL``.
        override_url: Sobrescrita opcional (``COLAB_MANAGER_LLM_BASE_URL``).

    Returns:
        URL normalizada sem barra final.
    """
    if override_url.strip():
        return override_url.strip().rstrip("/")
    clean_base = openai_base_url.strip().rstrip("/")
    if not clean_base:
        return ""
    parsed = urlparse(clean_base)
    host = (parsed.hostname or "").lower()
    mgr_parsed = urlparse(manager_url.strip())
    mgr_host = mgr_parsed.hostname or ""
    if host in _LOCAL_HOSTS and mgr_host and mgr_host.lower() not in _LOCAL_HOSTS:
        port_part = f":{parsed.port}" if parsed.port else ""
        new_netloc = f"{mgr_host}{port_part}"
        return urlunparse(
            (
                parsed.scheme or mgr_parsed.scheme or "http",
                new_netloc,
                parsed.path,
                parsed.params,
                parsed.query,
                parsed.fragment,
            )
        ).rstrip("/")
    return clean_base


def strip_think_tags(text: str) -> str:
    """Remove blocos ``<think>...</think>`` emitidos por modelos de raciocínio.

    Args:
        text: Conteúdo bruto retornado pelo modelo (ex.: Qwen3).

    Returns:
        Texto limpo sem blocos de raciocínio interno.
    """
    cleaned = _THINK_RE.sub("", text or "")
    # Caso o modelo tenha aberto <think> e atingido limite de tokens antes de fechar
    if "<think>" in cleaned.lower() and "</think>" not in cleaned.lower():
        idx = cleaned.lower().find("<think>")
        cleaned = cleaned[:idx]
    return cleaned.strip()


def _parse_json_object(raw_text: str) -> dict[str, object]:
    cleaned = strip_think_tags(raw_text)
    cleaned = _FENCE_START_RE.sub("", cleaned)
    cleaned = _FENCE_END_RE.sub("", cleaned).strip()
    try:
        parsed = orjson.loads(cleaned)
    except orjson.JSONDecodeError:
        start = cleaned.find("{")
        end = cleaned.rfind("}")
        if start == -1 or end <= start:
            raise ValueError("Resposta da IA não contém objeto JSON válido.") from None
        parsed = orjson.loads(cleaned[start : end + 1])
    if not isinstance(parsed, dict):
        raise ValueError("Resposta JSON da IA deve ser um objeto.")
    return parsed


def _build_auth_headers(api_key: str) -> dict[str, str]:
    headers = {"Content-Type": "application/json"}
    if api_key.strip():
        headers["Authorization"] = f"Bearer {api_key.strip()}"
    return headers


def _extract_start_metadata(payload: dict[str, object]) -> tuple[str, str, str, bool]:
    raw_session = payload.get("session")
    session_name = ""
    if isinstance(raw_session, dict):
        session_name = str(
            raw_session.get("name") or raw_session.get("session_name") or ""
        ).strip()
    if not session_name:
        session_name = str(
            payload.get("session_name")
            or payload.get("name")
            or (raw_session if isinstance(raw_session, str) else "")
            or config.COLAB_MANAGER_PRESET
        ).strip()

    endpoints = payload.get("endpoints")
    endpoint_url = ""
    if isinstance(endpoints, dict):
        endpoint_url = str(
            endpoints.get("openai_base_url") or endpoints.get("base_url") or ""
        ).strip()
    llm_base = str(
        payload.get("openai_base_url")
        or payload.get("llm_base_url")
        or payload.get("base_url")
        or endpoint_url
    ).strip()
    if not llm_base:
        raw_port = payload.get("local_port")
        if isinstance(raw_port, int) and raw_port > 0:
            llm_base = f"http://127.0.0.1:{raw_port}/v1"
    model = str(
        payload.get("ollama_model")
        or payload.get("model")
        or config.COLAB_MANAGER_MODEL
    ).strip()
    reused = bool(payload.get("reused", False))
    return session_name, llm_base, model or config.COLAB_MANAGER_MODEL, reused


class ColabSession:
    """Sessão ativa de inferência gerenciada pelo ``colab-manager``."""

    def __init__(
        self,
        session_name: str,
        llm_base_url: str,
        model: str,
        client: httpx.Client,
        reused: bool = False,
    ) -> None:
        """Inicializa a sessão ativa para reuso em chamadas de chat em lote.

        Args:
            session_name: Identificador da sessão no ``colab-manager``.
            llm_base_url: URL base OpenAI-compatible (sem ``/chat/completions``).
            model: Identificador do modelo (ex.: ``qwen3:14b``).
            client: Cliente HTTP persistente compartilhado com o gerenciador.
            reused: Indica se a sessão já estava ativa antes desta chamada.
        """
        self.session_name = session_name
        self.llm_base_url = llm_base_url.rstrip("/")
        self.model = model
        self.reused = reused
        self._client = client
        parsed_llm = urlparse(self.llm_base_url)
        llm_port = parsed_llm.port or (443 if parsed_llm.scheme == "https" else 80)
        self._headers = {
            "Content-Type": "application/json",
            "Authorization": "Bearer ollama",
            # Ollama rejeita Host != localhost/127.0.0.1 com 403 Forbidden
            # (proteção DNS rebinding mesmo com OLLAMA_ORIGINS='*').
            "Host": f"127.0.0.1:{llm_port}",
        }

    def chat_text(
        self,
        system_prompt: str,
        user_prompt: str,
        *,
        temperature: float = 0.2,
        max_tokens: int = 1200,
    ) -> str:
        """Executa ``POST /chat/completions`` e retorna o texto limpo da resposta.

        Args:
            system_prompt: Instrução de sistema para o modelo.
            user_prompt: Mensagem de contexto e tarefa do usuário.
            temperature: Temperatura de amostragem.
            max_tokens: Limite máximo de tokens na resposta.

        Returns:
            Texto limpo sem tags ``<think>``.

        Raises:
            httpx.HTTPError: Em falha de rede ou status HTTP diferente de 2xx.
            ValueError: Quando o payload não traz ``choices[0].message.content``.
        """
        url = f"{self.llm_base_url}/chat/completions"
        payload = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            "temperature": temperature,
            "max_tokens": max_tokens,
        }
        resp = self._client.post(url, json=payload, headers=self._headers)
        resp.raise_for_status()
        data = resp.json()
        try:
            content = str(data["choices"][0]["message"]["content"])
        except (KeyError, IndexError, TypeError) as exc:
            raise ValueError("Payload inválido de /chat/completions.") from exc
        cleaned = strip_think_tags(content)
        if not cleaned:
            raise ValueError("Modelo retornou conteúdo vazio.")
        return cleaned

    def chat_json(
        self,
        system_prompt: str,
        user_prompt: str,
        *,
        temperature: float = 0.2,
        max_tokens: int = 1200,
    ) -> dict[str, object]:
        """Executa ``POST /chat/completions`` e extrai um objeto JSON válido.

        Args:
            system_prompt: Instrução de sistema solicitando JSON.
            user_prompt: Dados de entrada para análise.
            temperature: Temperatura de amostragem.
            max_tokens: Limite máximo de tokens na resposta.

        Returns:
            Dicionário decodificado a partir da resposta do modelo.

        Raises:
            httpx.HTTPError: Em erro HTTP do servidor LLM.
            ValueError: Se a resposta não contiver JSON válido.
        """
        raw = self.chat_text(
            system_prompt,
            user_prompt,
            temperature=temperature,
            max_tokens=max_tokens,
        )
        return _parse_json_object(raw)


@contextmanager
def colab_batch_session(
    transport: httpx.BaseTransport | None = None,
) -> Iterator[ColabSession | None]:
    """Abre uma sessão do ``colab-manager`` e garante parada no ``finally``.

    Sobe o preset configurado via ``POST /api/presets/{preset}/start`` com
    ``wait=True`` e encerra ao sair do contexto com
    ``POST /api/sessions/{session_name}/stop`` para evitar gasto ocioso de
    Compute Units. Se ``COLAB_MANAGER_URL`` estiver vazio, produz ``None``.

    Args:
        transport: Transporte ``httpx`` opcional para testes unitários.

    Yields:
        ``ColabSession`` pronta para inferência em lote, ou ``None`` quando não
        configurado.

    Raises:
        httpx.HTTPError: Quando o start da sessão no ``colab-manager`` falha.
        RuntimeError: Quando a resposta não traz URL OpenAI-compatible utilizável.
    """
    manager_url = config.COLAB_MANAGER_URL.strip().rstrip("/")
    if not manager_url:
        yield None
        return

    preset = config.COLAB_MANAGER_PRESET.strip() or "ollama-l4-batch"
    timeout_sec = max(30, int(config.COLAB_MANAGER_TIMEOUT_SEC))
    headers = _build_auth_headers(config.COLAB_MANAGER_API_KEY)
    http_timeout = httpx.Timeout(float(timeout_sec), connect=15.0)
    session_name = ""
    reused = False

    with httpx.Client(timeout=http_timeout, transport=transport) as client:
        try:
            start_url = f"{manager_url}/api/presets/{preset}/start"
            resp = client.post(
                start_url,
                json={
                    "wait": True,
                    "timeout_sec": timeout_sec,
                    "reuse_if_running": True,
                    "stop_on_error": True,
                },
                headers=headers,
            )
            if resp.status_code == 502:
                try:
                    err_body = resp.json()
                    stage = err_body.get("failed_stage", "unknown")
                    detail = err_body.get("detail", resp.text[:200])
                    logger.warning(
                        "colab-manager falhou no provisionamento (stage=%s): %s",
                        stage,
                        detail,
                    )
                except ValueError:
                    pass
            resp.raise_for_status()
            payload = resp.json()
            if not isinstance(payload, dict):
                raise RuntimeError("Resposta inválida ao iniciar preset colab-manager.")

            session_name, raw_llm_base, model, reused = _extract_start_metadata(payload)
            llm_base = resolve_llm_base_url(
                raw_llm_base,
                manager_url,
                config.COLAB_MANAGER_LLM_BASE_URL,
            )
            if not llm_base:
                raise RuntimeError(
                    "colab-manager não retornou openai_base_url utilizável."
                )

            yield ColabSession(
                session_name=session_name,
                llm_base_url=llm_base,
                model=model,
                client=client,
                reused=reused,
            )
        finally:
            if session_name and not reused:
                stop_url = f"{manager_url}/api/sessions/{session_name}/stop"
                try:
                    stop_resp = client.post(stop_url, headers=headers)
                    stop_resp.raise_for_status()
                except httpx.HTTPError as exc:
                    logger.warning(
                        "Falha ao encerrar sessão colab-manager %s: %s",
                        session_name,
                        exc,
                    )


def check_colab_auth(
    transport: httpx.BaseTransport | None = None,
) -> dict[str, object] | None:
    """Consulta ``GET /api/colab/auth`` no ``colab-manager`` para diagnóstico.

    Args:
        transport: Transporte ``httpx`` opcional para testes unitários.

    Returns:
        Dicionário com ``status``, ``auth_mode``, ``ssh_key_found`` e ``detail``,
        ou ``None`` se ``COLAB_MANAGER_URL`` não estiver configurado ou falhar.
    """
    manager_url = config.COLAB_MANAGER_URL.strip().rstrip("/")
    if not manager_url:
        return None
    headers = _build_auth_headers(config.COLAB_MANAGER_API_KEY)
    try:
        with httpx.Client(timeout=10.0, transport=transport) as client:
            resp = client.get(f"{manager_url}/api/colab/auth", headers=headers)
            resp.raise_for_status()
            parsed = resp.json()
            return parsed if isinstance(parsed, dict) else None
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning("Falha ao consultar /api/colab/auth: %s", exc)
        return None


def _gemini_generate(
    system_prompt: str,
    user_prompt: str,
    *,
    json_mode: bool,
    temperature: float,
    max_tokens: int,
    transport: httpx.BaseTransport | None = None,
) -> AIResponse | None:
    api_key = config.GEMINI_API_KEY.strip()
    if not api_key:
        return None

    model = config.GEMINI_MODEL.strip() or "gemini-2.5-flash-lite"
    url = (
        "https://generativelanguage.googleapis.com/v1beta/models/"
        f"{model}:generateContent"
    )
    gen_cfg: dict[str, object] = {
        "temperature": temperature,
        "maxOutputTokens": max_tokens,
    }
    if json_mode:
        gen_cfg["responseMimeType"] = "application/json"

    body: dict[str, object] = {
        "systemInstruction": {"parts": [{"text": system_prompt}]},
        "contents": [{"parts": [{"text": user_prompt}]}],
        "generationConfig": gen_cfg,
    }
    headers = {
        "Content-Type": "application/json",
        "x-goog-api-key": api_key,
    }
    try:
        with httpx.Client(timeout=25.0, transport=transport) as client:
            resp = client.post(url, content=orjson.dumps(body), headers=headers)
            resp.raise_for_status()
            payload = resp.json()
        raw_text = str(payload["candidates"][0]["content"]["parts"][0]["text"])
        cleaned = strip_think_tags(raw_text)
        if not cleaned:
            return None
        return AIResponse(text=cleaned, provider="gemini", model=model)
    except (httpx.HTTPError, KeyError, IndexError, TypeError, ValueError) as exc:
        logger.warning("Falha no provedor Gemini (%s): %s", model, exc)
        return None


def generate_text_with_meta(
    system_prompt: str,
    user_prompt: str,
    *,
    active_session: ColabSession | None = None,
    temperature: float = 0.2,
    max_tokens: int = 1200,
    transport: httpx.BaseTransport | None = None,
) -> AIResponse | None:
    """Gera texto com provedor primário ``colab-manager`` e fallback Gemini.

    Args:
        system_prompt: Instrução de sistema.
        user_prompt: Prompt de entrada com contexto.
        active_session: Sessão ``ColabSession`` já aberta para reuso em lote.
        temperature: Temperatura de amostragem.
        max_tokens: Limite máximo de tokens da resposta.
        transport: Transporte ``httpx`` opcional para testes.

    Returns:
        ``AIResponse`` com texto e metadados de provedor/modelo, ou ``None``.
    """
    if active_session is not None:
        try:
            text = active_session.chat_text(
                system_prompt,
                user_prompt,
                temperature=temperature,
                max_tokens=max_tokens,
            )
            return AIResponse(
                text=text,
                provider="colab-manager",
                model=active_session.model,
            )
        except (httpx.HTTPError, ValueError, RuntimeError) as exc:
            logger.warning(
                "Falha na sessão ativa colab-manager; tentando fallback Gemini: %s",
                exc,
            )
    elif config.COLAB_MANAGER_URL.strip():
        try:
            with colab_batch_session(transport=transport) as session:
                if session is not None:
                    text = session.chat_text(
                        system_prompt,
                        user_prompt,
                        temperature=temperature,
                        max_tokens=max_tokens,
                    )
                    return AIResponse(
                        text=text,
                        provider="colab-manager",
                        model=session.model,
                    )
        except (httpx.HTTPError, ValueError, RuntimeError) as exc:
            logger.warning(
                "colab-manager indisponível; tentando fallback Gemini: %s",
                exc,
            )

    return _gemini_generate(
        system_prompt,
        user_prompt,
        json_mode=False,
        temperature=temperature,
        max_tokens=max_tokens,
        transport=transport,
    )


def generate_json_with_meta(
    system_prompt: str,
    user_prompt: str,
    *,
    active_session: ColabSession | None = None,
    temperature: float = 0.2,
    max_tokens: int = 1200,
    transport: httpx.BaseTransport | None = None,
) -> AIJsonResponse | None:
    """Gera objeto JSON com provedor primário ``colab-manager`` e fallback Gemini.

    Args:
        system_prompt: Instrução de sistema exigindo JSON válido.
        user_prompt: Prompt de entrada com contexto.
        active_session: Sessão ``ColabSession`` já aberta para reuso em lote.
        temperature: Temperatura de amostragem.
        max_tokens: Limite máximo de tokens da resposta.
        transport: Transporte ``httpx`` opcional para testes.

    Returns:
        ``AIJsonResponse`` com ``data`` e metadados de provedor/modelo, ou ``None``.
    """
    if active_session is not None:
        try:
            data = active_session.chat_json(
                system_prompt,
                user_prompt,
                temperature=temperature,
                max_tokens=max_tokens,
            )
            return AIJsonResponse(
                data=data,
                provider="colab-manager",
                model=active_session.model,
            )
        except (httpx.HTTPError, ValueError, RuntimeError) as exc:
            logger.warning(
                "Falha JSON na sessão colab-manager; tentando fallback Gemini: %s",
                exc,
            )
    elif config.COLAB_MANAGER_URL.strip():
        try:
            with colab_batch_session(transport=transport) as session:
                if session is not None:
                    data = session.chat_json(
                        system_prompt,
                        user_prompt,
                        temperature=temperature,
                        max_tokens=max_tokens,
                    )
                    return AIJsonResponse(
                        data=data,
                        provider="colab-manager",
                        model=session.model,
                    )
        except (httpx.HTTPError, ValueError, RuntimeError) as exc:
            logger.warning(
                "colab-manager indisponível para JSON; tentando fallback Gemini: %s",
                exc,
            )

    gem = _gemini_generate(
        system_prompt,
        user_prompt,
        json_mode=True,
        temperature=temperature,
        max_tokens=max_tokens,
        transport=transport,
    )
    if gem is None:
        return None
    try:
        parsed = _parse_json_object(gem.text)
    except ValueError as exc:
        logger.warning("Gemini retornou JSON inválido: %s", exc)
        return None
    return AIJsonResponse(data=parsed, provider=gem.provider, model=gem.model)


def generate_text(
    system_prompt: str,
    user_prompt: str,
    *,
    active_session: ColabSession | None = None,
    temperature: float = 0.2,
    max_tokens: int = 1200,
    transport: httpx.BaseTransport | None = None,
) -> str | None:
    """Atalho que retorna apenas o texto gerado pela camada ``ai_provider``.

    Args:
        system_prompt: Instrução de sistema.
        user_prompt: Prompt de entrada com contexto.
        active_session: Sessão ``ColabSession`` opcional para reuso em lote.
        temperature: Temperatura de amostragem.
        max_tokens: Limite máximo de tokens da resposta.
        transport: Transporte ``httpx`` opcional para testes.

    Returns:
        Texto limpo gerado pela IA, ou ``None`` em indisponibilidade.
    """
    res = generate_text_with_meta(
        system_prompt,
        user_prompt,
        active_session=active_session,
        temperature=temperature,
        max_tokens=max_tokens,
        transport=transport,
    )
    return res.text if res is not None else None


def generate_json(
    system_prompt: str,
    user_prompt: str,
    *,
    active_session: ColabSession | None = None,
    temperature: float = 0.2,
    max_tokens: int = 1200,
    transport: httpx.BaseTransport | None = None,
) -> dict[str, object] | None:
    """Atalho que retorna apenas o dicionário JSON gerado pela camada ``ai_provider``.

    Args:
        system_prompt: Instrução de sistema exigindo JSON.
        user_prompt: Prompt de entrada com contexto.
        active_session: Sessão ``ColabSession`` opcional para reuso em lote.
        temperature: Temperatura de amostragem.
        max_tokens: Limite máximo de tokens da resposta.
        transport: Transporte ``httpx`` opcional para testes.

    Returns:
        Objeto JSON decodificado, ou ``None`` em indisponibilidade.
    """
    res = generate_json_with_meta(
        system_prompt,
        user_prompt,
        active_session=active_session,
        temperature=temperature,
        max_tokens=max_tokens,
        transport=transport,
    )
    return res.data if res is not None else None
