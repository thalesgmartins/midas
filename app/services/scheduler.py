"""Agendador leve em segundo plano para cotações (15 min no pregão) e rotina diária."""

import asyncio
import logging
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from sqlmodel import Session

from app.core import config
from app.services import (
    ai_provider,
    analytics,
    benchmarks,
    briefing,
    events,
    fundamentals,
    jobs,
    performance,
    pluggy,
    pluggy_sync,
    quotes,
    screener,
)

logger = logging.getLogger(__name__)

BRT = ZoneInfo("America/Sao_Paulo")
QUOTES_INTERVAL_MINUTES = 15

_FIXED_B3_HOLIDAYS: frozenset[tuple[int, int]] = frozenset(
    {
        (1, 1),  # Confraternização Universal
        (4, 21),  # Tiradentes
        (5, 1),  # Dia do Trabalho
        (9, 7),  # Independência do Brasil
        (10, 12),  # Nossa Senhora Aparecida
        (11, 2),  # Finados
        (11, 15),  # Proclamação da República
        (11, 20),  # Dia da Consciência Negra
        (12, 25),  # Natal
    }
)


def _easter_sunday(year: int) -> date:
    """Calcula a data do Domingo de Páscoa (algoritmo gregoriano anônimo)."""
    a = year % 19
    b = year // 100
    c = year % 100
    d = b // 4
    e = b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i = c // 4
    k = c % 4
    el = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * el) // 451
    month = (h + el - 7 * m + 114) // 31
    day = ((h + el - 7 * m + 114) % 31) + 1
    return date(year, month, day)


def is_b3_holiday(day: date) -> bool:
    """Retorna True se ``day`` for feriado nacional sem pregão na B3.

    Args:
        day: Data civil a verificar.

    Returns:
        ``True`` quando não há pregão por feriado nacional.
    """
    if (day.month, day.day) in _FIXED_B3_HOLIDAYS:
        return True
    easter = _easter_sunday(day.year)
    movable = {
        easter - timedelta(days=48),  # Segunda de Carnaval
        easter - timedelta(days=47),  # Terça de Carnaval
        easter - timedelta(days=2),  # Sexta-feira Santa
        easter + timedelta(days=60),  # Corpus Christi
    }
    return day in movable


def is_b3_trading_hours(now: datetime) -> bool:
    """Retorna True durante o pregão da B3 (dias úteis sem feriado, 10:00–18:30 BRT).

    Args:
        now: Instante com fuso horário.

    Returns:
        ``True`` se a B3 estiver em horário regular de pregão.
    """
    local = now.astimezone(BRT)
    if local.weekday() >= 5 or is_b3_holiday(local.date()):
        return False
    minutes = local.hour * 60 + local.minute
    return (10 * 60) <= minutes <= (18 * 60 + 30)


def run_quotes_job(session: Session, on_progress: jobs.ProgressCallback) -> str:
    """Executa a atualização de cotações da carteira.

    Args:
        session: Sessão ativa do banco de dados.
        on_progress: Callback de progresso (concluído, total).
    Returns:
        Resultado da operação.
    """
    updated, failed = quotes.update_quotes(session)
    rf_updated = benchmarks.update_fixed_income_balances(session)
    analytics.clear_risk_cache()
    performance.clear_performance_cache()
    on_progress(updated + rf_updated, updated + rf_updated + len(failed))
    if updated == 0 and rf_updated == 0 and failed:
        tickers_preview = ", ".join(failed[:5])
        raise RuntimeError(
            f"Falha ao obter cotações na B3 para {len(failed)} ativo(s): "
            f"{tickers_preview}."
        )
    msg = f"{updated} cotações atualizadas."
    if rf_updated:
        msg = f"{updated} cotações e {rf_updated} RF atualizadas."
    return f"{msg} Falharam: {len(failed)} ({', '.join(failed[:3])})" if failed else msg


def run_rf_recalc_job(session: Session, on_progress: jobs.ProgressCallback) -> str:
    """Recalcula saldos de Renda Fixa pós-fixada via CDI (BCB SGS 12).

    Args:
        session: Sessão ativa do banco de dados.
        on_progress: Callback de progresso (concluído, total).

    Returns:
        Resumo da atualização de renda fixa.
    """
    updated = benchmarks.update_fixed_income_balances(session)
    analytics.clear_risk_cache()
    performance.clear_performance_cache()
    on_progress(1, 1)
    if updated == 0:
        return "Nenhum ativo RF elegível atualizado (verifique indexador CDI/data)."
    return f"{updated} ativo(s) de Renda Fixa recalculados via CDI."


def run_fundamentals_job(session: Session, on_progress: jobs.ProgressCallback) -> str:
    """Executa a coleta paralela de fundamentos e dividendos da carteira.

    Args:
        session: Sessão ativa do banco de dados.
        on_progress: Callback de progresso (concluído, total).
    Returns:
        Resultado da operação.
    """
    updated, failed = fundamentals.update_fundamentals(session, on_progress=on_progress)
    msg = f"{updated} fundamentos atualizados."
    return f"{msg} Falharam: {len(failed)}" if failed else msg


def run_screener_job(session: Session, on_progress: jobs.ProgressCallback) -> str:
    """Sincroniza ativos líquidos da B3 e avalia o universo do Screener em paralelo.

    Args:
        session: Sessão ativa do banco de dados.
        on_progress: Callback de progresso (concluído, total).
    Returns:
        Resultado da operação.
    """
    added = screener.sync_b3_universe(session)
    updated, failed = screener.update_screener_data(session, on_progress=on_progress)
    msg = f"{updated} ativos avaliados"
    if added:
        msg += f" (+{added} novos da B3)"
    return f"{msg}. Falharam: {len(failed)}" if failed else f"{msg}."


def run_risk_job(session: Session, on_progress: jobs.ProgressCallback) -> str:
    """Atualiza o histórico de fechamentos (2 anos) da carteira e do IBOV.

    Args:
        session: Sessão ativa do banco de dados.
        on_progress: Callback de progresso (concluído, total).
    Returns:
        Resultado da operação.
    """
    updated, failed = analytics.update_price_history(session)
    analytics.clear_risk_cache()
    performance.clear_performance_cache()
    on_progress(updated, updated + len(failed))
    msg = f"Histórico atualizado para {updated} ativos."
    return f"{msg} Sem dados: {len(failed)}" if failed else msg


def run_pluggy_sync_job(session: Session, on_progress: jobs.ProgressCallback) -> str:
    """Sincroniza carteira, ledger e proventos via Open Finance (Pluggy).

    Args:
        session: Sessão ativa do banco de dados.
        on_progress: Callback de progresso (concluído, total).

    Returns:
        Resumo da sincronização (ativos, transações e proventos importados).
    """
    res = pluggy_sync.sync_from_pluggy(session, on_progress=on_progress)
    return (
        f"Pluggy sincronizado: {res.assets_updated + res.assets_created} ativos, "
        f"+{res.transactions_added} transações, +{res.income_events_added} proventos "
        f"(cota {res.snapshot_quota:.2f})."
    )


def run_events_job(session: Session, on_progress: jobs.ProgressCallback) -> str:
    """Sincroniza Fatos Relevantes e Avisos aos Acionistas da CVM (IPE).

    Args:
        session: Sessão ativa do banco de dados.
        on_progress: Callback de progresso (concluído, total).
    Returns:
        Resultado da operação.
    """
    created, notified = events.sync_cvm_events(session)
    on_progress(1, 1)
    msg = f"{created} novos eventos da CVM"
    return f"{msg} ({notified} alertas enviados)." if notified else f"{msg}."


def run_events_ai_batch_job(
    session: Session,
    on_progress: jobs.ProgressCallback,
) -> str:
    """Sincroniza eventos CVM/FNet e resume pendentes em lote via IA.

    Args:
        session: Sessão ativa do banco de dados.
        on_progress: Callback de progresso (concluído, total).

    Returns:
        Resumo dos eventos sincronizados, resumidos e alertados.
    """
    created, notified_sync = events.sync_cvm_events(session)
    batch = events.summarize_pending_events_batch(session)
    on_progress(1, 1)
    total_notified = notified_sync + batch["notified"]
    return (
        f"Lote CVM/IA: +{created} novos, {batch['summarized']}/{batch['pending']} "
        f"resumidos ({total_notified} alertas)."
    )


def run_daily_briefing_job(
    session: Session,
    on_progress: jobs.ProgressCallback,
) -> str:
    """Gera e persiste o briefing diário da carteira via IA pós-fechamento.

    Args:
        session: Sessão ativa do banco de dados.
        on_progress: Callback de progresso (concluído, total).

    Returns:
        Mensagem resumida indicando provedor/modelo ou motivo de omissão.
    """
    row = briefing.generate_daily_briefing(session, send_telegram=True)
    on_progress(1, 1)
    if row is None:
        return "Briefing diário não gerado (IA indisponível ou resposta vazia)."
    tg = " · Telegram enviado" if row.sent_telegram else ""
    return (
        f"Briefing {row.ref_date.strftime('%d/%m')} ({row.provider}/{row.model}){tg}."
    )


_DAILY_JOBS: tuple[tuple[str, int, jobs.JobFn, str], ...] = (
    (
        "fundamentals",
        0,
        run_fundamentals_job,
        "Atualização diária de fundamentos...",
    ),
    (
        "screener",
        15,
        run_screener_job,
        "Atualização diária do Screener B3...",
    ),
    (
        "events",
        30,
        run_events_job,
        "Sincronização diária da CVM (IPE)...",
    ),
    (
        "risk",
        45,
        run_risk_job,
        "Atualização diária do histórico de 2 anos (B3)...",
    ),
    (
        "pluggy_sync",
        50,
        run_pluggy_sync_job,
        "Sincronização diária Open Finance (Pluggy)...",
    ),
    (
        "daily_briefing",
        55,
        run_daily_briefing_job,
        "Gerando briefing diário da carteira (IA)...",
    ),
)

_EVENTS_AI_BATCH_HOURS: tuple[int, ...] = (12, 18)


def trigger_intraday_ai_batch(
    now: datetime,
    last_run_by_window: dict[str, date],
) -> str | None:
    """Dispara o batch de resumos CVM/FIIs às 12:00 e 18:00 BRT em dias úteis.

    Args:
        now: Instante atual com fuso horário.
        last_run_by_window: Mapa mutável ``window_key -> última data executada``.

    Returns:
        Chave da janela disparada (``events_ai_12h``/``events_ai_18h``) ou ``None``.
    """
    if not ai_provider.is_ai_enabled():
        return None
    local = now.astimezone(BRT)
    today = local.date()
    if local.weekday() >= 5 or is_b3_holiday(today):
        return None
    if local.hour not in _EVENTS_AI_BATCH_HOURS:
        return None

    window_key = f"events_ai_{local.hour}h"
    if last_run_by_window.get(window_key) == today:
        return None
    if jobs.get_state("events_ai").status == "running":
        return None

    last_run_by_window[window_key] = today
    jobs.trigger(
        "events_ai",
        run_events_ai_batch_job,
        f"Batch CVM/FIIs + IA ({local.hour:02d}h BRT)...",
    )
    return window_key


def trigger_next_daily_job(
    now: datetime,
    last_run_by_job: dict[str, date],
) -> str | None:
    """Dispara no máximo um job diário por vez após 19h BRT em dias úteis.

    Evita disparo simultâneo de múltiplos jobs pesados no boot pós-19h,
    reduzindo contenção de escrita no SQLite e rate-limit de provedores.

    Args:
        now: Instante atual com fuso horário.
        last_run_by_job: Mapa mutável ``job_name -> última data disparada``.

    Returns:
        Nome do job disparado neste ciclo, ou ``None`` se nenhum for elegível.
    """
    local = now.astimezone(BRT)
    today = local.date()
    if local.weekday() >= 5 or is_b3_holiday(today) or local.hour < 19:
        return None

    for job_name, _, _, _ in _DAILY_JOBS:
        if jobs.get_state(job_name).status == "running":
            return None

    for job_name, min_minute, fn, message in _DAILY_JOBS:
        if last_run_by_job.get(job_name) == today:
            continue
        if job_name == "pluggy_sync" and (
            not config.is_pluggy_enabled() or pluggy.resolve_item_id() is None
        ):
            continue
        if job_name == "daily_briefing" and not ai_provider.is_ai_enabled():
            continue
        if local.hour == 19 and local.minute < min_minute:
            continue
        last_run_by_job[job_name] = today
        jobs.trigger(job_name, fn, message)
        return job_name
    return None


async def scheduler_loop() -> None:
    """Loop periódico iniciado no lifespan do FastAPI."""
    last_quotes_slot: tuple[date, int] | None = None
    last_daily_run: dict[str, date] = {}
    last_window_run: dict[str, date] = {}

    logger.info(
        "Agendador automático do Midas iniciado (cotações a cada 15 min no pregão)."
    )
    await asyncio.sleep(120)
    while True:
        try:
            now = datetime.now(BRT)
            today = now.date()

            if is_b3_trading_hours(now):
                slot = (today, (now.hour * 60 + now.minute) // QUOTES_INTERVAL_MINUTES)
                if slot != last_quotes_slot:
                    last_quotes_slot = slot
                    jobs.trigger(
                        "quotes",
                        run_quotes_job,
                        "Atualização automática de cotações...",
                    )

            trigger_intraday_ai_batch(now, last_window_run)
            trigger_next_daily_job(now, last_daily_run)
        except Exception:
            logger.exception("Erro no ciclo do agendador automático")

        await asyncio.sleep(60)
