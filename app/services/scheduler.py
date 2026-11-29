"""Agendador leve em segundo plano para cotações (15 min no pregão) e rotina diária."""

import asyncio
import logging
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from sqlmodel import Session

from app.services import analytics, events, fundamentals, jobs, quotes, screener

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
    on_progress(updated, updated + len(failed))
    if updated == 0 and failed:
        tickers_preview = ", ".join(failed[:5])
        raise RuntimeError(
            f"Falha ao obter cotações na B3 para {len(failed)} ativo(s): "
            f"{tickers_preview}."
        )
    msg = f"{updated} cotações atualizadas."
    return f"{msg} Falharam: {len(failed)} ({', '.join(failed[:3])})" if failed else msg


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
    on_progress(updated, updated + len(failed))
    msg = f"Histórico atualizado para {updated} ativos."
    return f"{msg} Sem dados: {len(failed)}" if failed else msg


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


async def scheduler_loop() -> None:
    """Loop periódico iniciado no lifespan do FastAPI."""
    last_quotes_slot: tuple[date, int] | None = None
    last_daily_fundamentals: date | None = None
    last_daily_screener: date | None = None
    last_daily_events: date | None = None
    last_daily_risk: date | None = None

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

            if now.weekday() < 5 and not is_b3_holiday(today) and now.hour >= 19:
                if last_daily_fundamentals != today:
                    last_daily_fundamentals = today
                    jobs.trigger(
                        "fundamentals",
                        run_fundamentals_job,
                        "Atualização diária de fundamentos...",
                    )
                if now.minute >= 15 and last_daily_screener != today:
                    last_daily_screener = today
                    jobs.trigger(
                        "screener",
                        run_screener_job,
                        "Atualização diária do Screener B3...",
                    )
                if now.minute >= 30 and last_daily_events != today:
                    last_daily_events = today
                    jobs.trigger(
                        "events",
                        run_events_job,
                        "Sincronização diária da CVM (IPE)...",
                    )
                if now.minute >= 45 and last_daily_risk != today:
                    last_daily_risk = today
                    jobs.trigger(
                        "risk",
                        run_risk_job,
                        "Atualização diária do histórico de 2 anos (B3)...",
                    )
        except Exception:
            logger.exception("Erro no ciclo do agendador automático")

        await asyncio.sleep(60)
