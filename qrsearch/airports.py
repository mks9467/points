"""Airport metadata and region presets.

The presets are a curated snapshot of Qatar Airways' network (late 2026). Qatar
adds, drops and resumes routes often, so every list can be overridden or
extended in ``config.toml`` (``[regions]``), and any IATA code can be used
directly wherever a region name is accepted.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping

HUB = "DOH"

# code -> (city, country, region)
AIRPORTS: dict[str, tuple[str, str, str]] = {}
_REGION_ORDER: list[str] = []


def _add(region: str, rows: str) -> None:
    _REGION_ORDER.append(region)
    for line in rows.strip().splitlines():
        code, city, country = (part.strip() for part in line.split("|"))
        AIRPORTS[code] = (city, country, region)


_add("NORTH_AMERICA", """
ATL | Atlanta | US
BOS | Boston | US
ORD | Chicago | US
DFW | Dallas/Fort Worth | US
IAH | Houston | US
LAX | Los Angeles | US
MIA | Miami | US
JFK | New York | US
PHL | Philadelphia | US
SFO | San Francisco | US
SEA | Seattle | US
IAD | Washington | US
YUL | Montreal | CA
YYZ | Toronto | CA
""")

_add("EAST_ASIA", """
HKG | Hong Kong | HK
ICN | Seoul | KR
NRT | Tokyo Narita | JP
HND | Tokyo Haneda | JP
KIX | Osaka | JP
PKX | Beijing Daxing | CN
PVG | Shanghai | CN
CAN | Guangzhou | CN
HGH | Hangzhou | CN
TFU | Chengdu | CN
""")

_add("SOUTHEAST_ASIA", """
BKK | Bangkok | TH
HKT | Phuket | TH
SIN | Singapore | SG
KUL | Kuala Lumpur | MY
PEN | Penang | MY
CGK | Jakarta | ID
DPS | Bali | ID
MNL | Manila | PH
CEB | Cebu | PH
CRK | Clark | PH
SGN | Ho Chi Minh City | VN
HAN | Hanoi | VN
""")

_add("SOUTH_ASIA", """
DEL | Delhi | IN
BOM | Mumbai | IN
BLR | Bengaluru | IN
MAA | Chennai | IN
HYD | Hyderabad | IN
CCU | Kolkata | IN
COK | Kochi | IN
TRV | Thiruvananthapuram | IN
CCJ | Kozhikode | IN
AMD | Ahmedabad | IN
GOX | Goa | IN
NAG | Nagpur | IN
ATQ | Amritsar | IN
KHI | Karachi | PK
LHE | Lahore | PK
ISB | Islamabad | PK
PEW | Peshawar | PK
MUX | Multan | PK
SKT | Sialkot | PK
DAC | Dhaka | BD
CMB | Colombo | LK
MLE | Male | MV
KTM | Kathmandu | NP
""")

# Central Asia and the Caucasus.
_add("CENTRAL_ASIA", """
ALA | Almaty | KZ
TAS | Tashkent | UZ
GYD | Baku | AZ
TBS | Tbilisi | GE
EVN | Yerevan | AM
""")

_add("MIDDLE_EAST", """
DOH | Doha | QA
DXB | Dubai | AE
MCT | Muscat | OM
SLL | Salalah | OM
BAH | Bahrain | BH
KWI | Kuwait | KW
RUH | Riyadh | SA
JED | Jeddah | SA
DMM | Dammam | SA
MED | Medina | SA
AMM | Amman | JO
BEY | Beirut | LB
BGW | Baghdad | IQ
BSR | Basra | IQ
NJF | Najaf | IQ
EBL | Erbil | IQ
IKA | Tehran | IR
""")

_add("EUROPE", """
LHR | London Heathrow | GB
LGW | London Gatwick | GB
MAN | Manchester | GB
EDI | Edinburgh | GB
BHX | Birmingham | GB
DUB | Dublin | IE
CDG | Paris | FR
NCE | Nice | FR
FRA | Frankfurt | DE
MUC | Munich | DE
BER | Berlin | DE
DUS | Dusseldorf | DE
HAM | Hamburg | DE
AMS | Amsterdam | NL
BRU | Brussels | BE
MAD | Madrid | ES
BCN | Barcelona | ES
MXP | Milan | IT
FCO | Rome | IT
VCE | Venice | IT
ZRH | Zurich | CH
GVA | Geneva | CH
VIE | Vienna | AT
CPH | Copenhagen | DK
ARN | Stockholm | SE
OSL | Oslo | NO
HEL | Helsinki | FI
LIS | Lisbon | PT
ATH | Athens | GR
IST | Istanbul | TR
SAW | Istanbul Sabiha | TR
WAW | Warsaw | PL
KRK | Krakow | PL
PRG | Prague | CZ
BUD | Budapest | HU
OTP | Bucharest | RO
SOF | Sofia | BG
BEG | Belgrade | RS
ZAG | Zagreb | HR
""")

_add("AFRICA", """
CAI | Cairo | EG
CMN | Casablanca | MA
RAK | Marrakesh | MA
TUN | Tunis | TN
ALG | Algiers | DZ
ADD | Addis Ababa | ET
NBO | Nairobi | KE
MBA | Mombasa | KE
DAR | Dar es Salaam | TZ
JRO | Kilimanjaro | TZ
ZNZ | Zanzibar | TZ
EBB | Entebbe | UG
KGL | Kigali | RW
LUN | Lusaka | ZM
HRE | Harare | ZW
MPM | Maputo | MZ
JNB | Johannesburg | ZA
CPT | Cape Town | ZA
DUR | Durban | ZA
WDH | Windhoek | NA
LOS | Lagos | NG
ABV | Abuja | NG
ACC | Accra | GH
SEZ | Seychelles | SC
MRU | Mauritius | MU
PZU | Port Sudan | SD
""")

_add("OCEANIA", """
SYD | Sydney | AU
MEL | Melbourne | AU
PER | Perth | AU
BNE | Brisbane | AU
ADL | Adelaide | AU
CBR | Canberra | AU
AKL | Auckland | NZ
""")

_add("SOUTH_AMERICA", """
GRU | Sao Paulo | BR
EZE | Buenos Aires | AR
BOG | Bogota | CO
""")

_ASIA_PARTS = ("EAST_ASIA", "SOUTHEAST_ASIA", "SOUTH_ASIA", "CENTRAL_ASIA")


def builtin_regions() -> dict[str, list[str]]:
    regions: dict[str, list[str]] = {name: [] for name in _REGION_ORDER}
    for code, (_city, _country, region) in AIRPORTS.items():
        regions[region].append(code)
    regions["ASIA"] = [c for part in _ASIA_PARTS for c in regions[part]]
    regions["NA"] = list(regions["NORTH_AMERICA"])
    regions["HUB"] = [HUB]
    return regions


def all_regions(custom: Mapping[str, Iterable[str]] | None = None) -> dict[str, list[str]]:
    regions = builtin_regions()
    for name, codes in (custom or {}).items():
        regions[name.upper()] = [str(c) for c in codes]
    return regions


def _is_code(token: str) -> bool:
    return len(token) == 3 and token.isalpha()


def expand(tokens: Iterable[str] | str, custom: Mapping[str, Iterable[str]] | None = None) -> list[str]:
    """Expand region names and IATA codes into an ordered, de-duplicated code list.

    Tokens may be region names (``ASIA``), IATA codes (``BKK``), comma separated
    strings, and exclusions prefixed with ``-`` or ``!`` (``-PEW``,
    ``-SOUTH_ASIA``). Custom regions may reference other regions.
    """
    if isinstance(tokens, str):
        tokens = [tokens]
    regions = all_regions(custom)

    def resolve(name: str, seen: frozenset[str]) -> list[str]:
        key = name.strip().upper()
        if key in regions and key not in seen:
            return combine(regions[key], seen | {key})
        if _is_code(key):
            return [key]
        raise ValueError(f"Unknown region or airport code: {name!r}. Known regions: {', '.join(sorted(regions))}")

    def combine(items: Iterable[str], seen: frozenset[str]) -> list[str]:
        # Includes in order, minus exclusions, at every level (so a region may exclude too).
        include: list[str] = []
        exclude: set[str] = set()
        for raw in items:
            for token in str(raw).split(","):
                token = token.strip()
                if not token:
                    continue
                if token[0] in "-!":
                    exclude.update(resolve(token[1:], seen))
                else:
                    include.extend(resolve(token, seen))
        out: list[str] = []
        for code in include:
            if code not in exclude and code not in out:
                out.append(code)
        return out

    return combine(tokens, frozenset())


def describe(code: str) -> str:
    info = AIRPORTS.get(code)
    return f"{code} {info[0]}" if info else code


def city(code: str) -> str:
    info = AIRPORTS.get(code)
    return info[0] if info else code


def region_of(code: str) -> str | None:
    info = AIRPORTS.get(code)
    return info[2] if info else None
