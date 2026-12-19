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


def allocate(total, weights) -> list[Decimal]:
    """Split total (THB) over the lines in proportion to weights (their FOB in THB), to the satang.
    Each line gets its share rounded down; the satang left over go one each to the lines with the
    largest remainders (ties: the earlier line), so the shares always add up to total exactly."""
    total, weights = money(total), [Decimal(w) for w in weights]
    whole = sum(weights)
    if not whole:
        return [Decimal(0)] * len(weights)
    cents = int(total / CENT)
    exact = [Decimal(cents) * w / whole for w in weights]
    shares = [int(x) for x in exact]  # floor: every weight is positive
    leftover = cents - sum(shares)
    for i in sorted(range(len(weights)), key=lambda i: (-(exact[i] - shares[i]), i))[:leftover]:
        shares[i] += 1
    return [Decimal(c) * CENT for c in shares]


@dataclass(frozen=True)
class ImportInvoice:
    lines: list[ImportTax]  # one per invoice line, in order
    total: ImportTax        # the sums: what the invoice as a whole costs


def calculate_import_invoice(lines, freight, insurance, vat_rate, exchange_rate=1) -> ImportInvoice:
    """An invoice with several products. lines: [(fob, duty_rate), ...] in the invoice currency.

    Freight and insurance are for the whole shipment: converted to THB, then shared over the lines
    in proportion to each line's FOB (THB), as customs values each item at its own CIF. Each line
    then gets duty at its own product's rate and VAT on its CIF + duty, exactly as a one-product
    invoice is calculated; the invoice totals are the sums of the lines.
    """
    fobs = [to_thb(fob, exchange_rate) for fob, _ in lines]
    freights = allocate(to_thb(freight, exchange_rate), fobs)
    insurances = allocate(to_thb(insurance, exchange_rate), fobs)
    out = [calculate_import_tax(fob, fr, ins, rate, vat_rate)  # already THB: rate 1
           for fob, fr, ins, (_, rate) in zip(fobs, freights, insurances, lines)]
    sums = [sum((getattr(r, f) for r in out), Decimal(0)) for f in ImportTax.__dataclass_fields__]
    return ImportInvoice(out, ImportTax(*sums))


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


@dataclass(frozen=True)
class SaleInvoice:
    lines: list[Decimal]  # each line's amount in THB
    total: SaleTax


def calculate_sale_invoice(amounts, vat_rate, is_export, exchange_rate=1) -> SaleInvoice:
    """A sales invoice with several products: each line is converted to THB, and VAT is charged
    once on the invoice total (as on a tax invoice), so it is never off by rounding per line."""
    thb = [to_thb(a, exchange_rate) for a in amounts]
    return SaleInvoice(thb, calculate_sale_tax(sum(thb, Decimal(0)), vat_rate, is_export))
