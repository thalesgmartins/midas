"""Modelos persistidos da carteira."""

from datetime import date, datetime
from enum import StrEnum
from typing import Optional

from sqlalchemy import Column, UniqueConstraint
from sqlalchemy import Enum as SAEnum
from sqlmodel import Field, Relationship, SQLModel


class AssetStatus(StrEnum):
    """Situação de um ativo perante o motor de aporte."""

    ATIVO = "ativo"
    EM_REVISAO = "em_revisao"  # tese congelada: sem aporte e sem sugestão de venda


class AssetType(StrEnum):
    """Veículo fiscal e de valuation de um ativo (independente da sub-meta)."""

    ACAO = "acao"
    FII = "fii"
    ETF = "etf"
    BDR = "bdr"
    RF_TITULO = "rf_titulo"
    FUNDO = "fundo"
    CRIPTO = "cripto"


class BandMode(StrEnum):
    """Regra de banda de desbalanceamento de uma classe."""

    PP = "pp"  # faixa fixa em pontos percentuais: [meta - banda, meta + banda]
    HALF_DOUBLE = "half_double"  # regra metade/dobro: [meta / 2, meta * 2]


class TransactionType(StrEnum):
    """Tipo de movimentação financeira registrada no ledger."""

    BUY = "buy"
    SELL = "sell"
    DEPOSIT = "deposit"
    WITHDRAW = "withdraw"
    SPLIT = "split"
    INPLIT = "inplit"
    BONUS = "bonus"
    AMORTIZATION = "amortization"


class IncomeType(StrEnum):
    """Tipo de provento líquido recebido na carteira."""

    DIVIDENDO = "dividendo"
    JCP = "jcp"
    RENDIMENTO_FII = "rendimento_fii"
    OUTROS = "outros"


class AssetClass(SQLModel, table=True):
    """Classe de ativo (Ações, FIIs, Renda Fixa) com meta e banda de tolerância."""

    id: int | None = Field(default=None, primary_key=True)
    name: str = Field(index=True, unique=True)
    target_pct: float = 0.0
    band_pp: float = 5.0
    band_down_pp: float | None = None
    band_up_pp: float | None = None
    band_mode: BandMode = Field(
        default=BandMode.PP,
        sa_column=Column(
            SAEnum(
                BandMode, values_callable=lambda enum: [member.value for member in enum]
            ),
            nullable=False,
            server_default=BandMode.PP.value,
        ),
    )
    sort_order: int = 0
    parent_id: int | None = Field(default=None, foreign_key="assetclass.id", index=True)

    assets: list["Asset"] = Relationship(back_populates="asset_class")


class Asset(SQLModel, table=True):
    """Posição em ativo. Ativos divisíveis usam ``balance`` em vez de cotas."""

    id: int | None = Field(default=None, primary_key=True)
    ticker: str = Field(index=True, unique=True)
    asset_class_id: int = Field(foreign_key="assetclass.id")
    segment: str = ""

    quantity: float = 0.0
    avg_price: float = 0.0
    current_price: float = 0.0

    divisible: bool = False
    balance: float = 0.0
    principal_cost: float | None = None
    rf_indexer: str | None = None
    rf_rate_pct: float | None = None
    rf_start_date: date | None = None

    weight: float = 1.0
    status: AssetStatus = AssetStatus.ATIVO
    asset_type: AssetType = Field(
        default=AssetType.ACAO,
        sa_column=Column(
            SAEnum(
                AssetType,
                values_callable=lambda enum: [member.value for member in enum],
            ),
            nullable=False,
            server_default=AssetType.ACAO.value,
        ),
    )
    price_ceiling: float | None = None
    notes: str = ""

    price_updated_at: datetime | None = None

    asset_class: AssetClass | None = Relationship(back_populates="assets")
    fundamentals: Optional["AssetFundamentals"] = Relationship(  # noqa: UP045
        back_populates="asset", sa_relationship_kwargs={"uselist": False}
    )

    @property
    def value(self) -> float:
        """Valor de mercado atual da posição.

        Returns:
            Resultado da operação.
        """
        return self.balance if self.divisible else self.quantity * self.current_price

    @property
    def cost(self) -> float:
        """Custo de aquisição da posição (quantidade x preço médio ou principal RF).

        Returns:
            Resultado da operação.
        """
        if self.divisible:
            if self.principal_cost is not None and self.principal_cost > 0:
                return self.principal_cost
            return self.balance
        return self.quantity * self.avg_price

    @property
    def variation_pct(self) -> float | None:
        """Variação percentual do valor atual sobre o custo de aquisição.

        Returns:
            Resultado da operação.
        """
        if self.divisible:
            if self.principal_cost is not None and self.principal_cost > 0:
                return (self.balance / self.cost - 1.0) * 100.0
            return None
        if not self.avg_price:
            return None
        return (self.current_price / self.avg_price - 1) * 100


class AssetFundamentals(SQLModel, table=True):
    """Indicadores fundamentalistas e proventos coletados para um ativo."""

    id: int | None = Field(default=None, primary_key=True)
    asset_id: int = Field(foreign_key="asset.id", unique=True, index=True)

    lpa: float | None = None  # Lucro por ação (12m)
    vpa: float | None = None  # Valor patrimonial por ação/cota
    pl: float | None = None  # Preço / Lucro
    pvp: float | None = None  # Preço / Valor Patrimonial
    roe: float | None = (
        None  # Retorno sobre patrimônio líquido (decimal, ex: 0.20 = 20%)
    )
    payout: float | None = None  # Payout (decimal, ex: 0.40 = 40%)
    div_12m: float | None = None  # Proventos por cota nos últimos 12 meses (R$)
    div_avg_5y: float | None = None  # Média anual de proventos até 5 anos (R$)

    updated_at: datetime | None = None

    asset: Asset | None = Relationship(back_populates="fundamentals")


class WatchlistAsset(SQLModel, table=True):
    """Ativo candidato monitorado no Screener e na Watchlist."""

    id: int | None = Field(default=None, primary_key=True)
    ticker: str = Field(index=True, unique=True)
    class_name: str = "Ações"
    segment: str = ""
    is_perennial: bool = False
    in_watchlist: bool = False

    current_price: float | None = None
    lpa: float | None = None
    vpa: float | None = None
    pl: float | None = None
    pvp: float | None = None
    roe: float | None = None
    payout: float | None = None
    div_12m: float | None = None
    div_avg_5y: float | None = None
    profit_margin: float | None = None  # Margem líquida (decimal, ex: 0.15 = 15%)
    debt_to_equity: float | None = None  # Dívida / PL em % (ex: 120.0 = 120%)
    drawdown_52w: float | None = (
        None  # Queda desde a máxima de 52 semanas em % (negativo)
    )
    updated_at: datetime | None = None


class PricePoint(SQLModel, table=True):
    """Fechamento diário histórico usado para volatilidade, correlação e cenários."""

    __table_args__ = (
        UniqueConstraint("ticker", "ref_date", name="uq_pricepoint_ticker_date"),
    )

    id: int | None = Field(default=None, primary_key=True)
    ticker: str = Field(index=True)
    ref_date: date = Field(index=True)
    close: float


class MarketEvent(SQLModel, table=True):
    """Fato relevante, aviso aos acionistas ou comunicado oficial da CVM (IPE)."""

    id: int | None = Field(default=None, primary_key=True)
    protocol: str = Field(index=True, unique=True)
    ticker: str = Field(index=True)
    company_name: str
    category: str
    subject: str
    published_at: date = Field(index=True)
    document_url: str
    ai_summary: str | None = None
    sentiment: str | None = None  # positivo | neutro | negativo
    is_read: bool = False
    notified: bool = False
    created_at: datetime


class Transaction(SQLModel, table=True):
    """Movimentação imutável de compra, venda, aporte ou resgate no ledger."""

    id: int | None = Field(default=None, primary_key=True)
    external_id: str | None = Field(default=None, index=True, unique=True)
    ticker: str = Field(index=True)
    asset_class: str = ""
    tx_type: TransactionType = Field(
        sa_column=Column(
            SAEnum(
                TransactionType,
                values_callable=lambda enum: [member.value for member in enum],
            ),
            nullable=False,
        )
    )
    trade_date: date = Field(index=True)
    quantity: float = 0.0
    unit_price: float = 0.0
    total_amount: float = 0.0
    fees: float = 0.0
    source: str = "manual"
    notes: str = ""
    created_at: datetime


class IncomeEvent(SQLModel, table=True):
    """Provento líquido efetivamente recebido (dividendo, JCP ou rendimento FII)."""

    id: int | None = Field(default=None, primary_key=True)
    external_id: str | None = Field(default=None, index=True, unique=True)
    ticker: str = Field(index=True)
    income_type: IncomeType = Field(
        sa_column=Column(
            SAEnum(
                IncomeType,
                values_callable=lambda enum: [member.value for member in enum],
            ),
            nullable=False,
        )
    )
    pay_date: date = Field(index=True)
    net_amount: float = 0.0
    source: str = "manual"
    notes: str = ""
    created_at: datetime


class PortfolioSnapshot(SQLModel, table=True):
    """Snapshot diário de patrimônio e cota acumulada (base 100, estilo Ward)."""

    id: int | None = Field(default=None, primary_key=True)
    ref_date: date = Field(index=True, unique=True)
    total_value: float
    net_flow: float = 0.0
    quota_value: float = 100.0
    income_received: float = 0.0
    created_at: datetime


class DecisionSnapshot(SQLModel, table=True):
    """Diário silencioso 1:1 de contexto no momento de uma ordem BUY/SELL."""

    id: int | None = Field(default=None, primary_key=True)
    transaction_id: int = Field(foreign_key="transaction.id", unique=True, index=True)
    decision_source: str = Field(index=True)
    exec_price: float = 0.0
    valuation_status: str | None = None
    consensus_ceiling: float | None = None
    margin_of_safety_pct: float | None = None
    class_diff_pp: float | None = None
    bench_cdi_idx: float | None = None
    bench_ibov_close: float | None = None
    bench_ifix_close: float | None = None
    portfolio_sharpe_at_trade: float | None = None
    expected_dy_pct: float | None = None
    created_at: datetime


class DailyBriefing(SQLModel, table=True):
    """Briefing diário da carteira gerado por IA pós-fechamento ou sob demanda."""

    id: int | None = Field(default=None, primary_key=True)
    ref_date: date = Field(index=True, unique=True)
    summary_md: str
    highlights_json: str = "[]"
    provider: str = ""
    model: str = ""
    sent_telegram: bool = False
    created_at: datetime
