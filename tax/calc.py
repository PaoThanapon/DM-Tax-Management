"""Tax calculations. Pure functions: no database, easy to test and to read in a demo.

All money is Decimal, rounded to satang (0.01) with ROUND_HALF_UP.
Rates are percentages, e.g. Decimal("7") means 7%.
"""
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal

CENT = Decimal("0.01")


def money(value) -> Decimal:
    return Decimal(value).quantize(CENT, rounding=ROUND_HALF_UP)


def to_thb(amount, exchange_rate) -> Decimal:
    """Convert a foreign amount (e.g. KRW) to THB. exchange_rate = THB per 1 unit."""
    return money(Decimal(amount) * Decimal(exchange_rate))


@dataclass(frozen=True)
class ImportTax:
    fob: Decimal
    freight: Decimal
    insurance: Decimal
    cif: Decimal
    duty: Decimal
    vat: Decimal
    total_tax: Decimal
    landed_cost: Decimal  # cost of the goods: CIF + duty (import VAT is reclaimed as input VAT)
    total_paid: Decimal   # cash paid out for the shipment: CIF + duty + import VAT


def calculate_import_tax(fob, freight, insurance, duty_rate, vat_rate, exchange_rate=1) -> ImportTax:
    """CIF = FOB + freight + insurance; duty = CIF x duty%; VAT = (CIF + duty) x VAT%.

    Amounts are in the purchase currency; each is converted to THB first,
    because customs values are assessed in THB.
    """
    fob, freight, insurance = (to_thb(x, exchange_rate) for x in (fob, freight, insurance))
    cif = fob + freight + insurance
    duty = money(cif * Decimal(duty_rate) / 100)
    vat = money((cif + duty) * Decimal(vat_rate) / 100)
    total_tax = duty + vat
    return ImportTax(fob, freight, insurance, cif, duty, vat, total_tax, cif + duty, cif + total_tax)


@dataclass(frozen=True)
class SaleTax:
    amount: Decimal
    vat_rate: Decimal
    vat: Decimal
    total: Decimal


def calculate_sale_tax(amount, vat_rate, is_export, exchange_rate=1) -> SaleTax:
    """Domestic sale: VAT at vat_rate. Export: VAT 0%."""
    amount = to_thb(amount, exchange_rate)
    rate = Decimal(0) if is_export else Decimal(vat_rate)
    vat = money(amount * rate / 100)
    return SaleTax(amount, rate, vat, amount + vat)
