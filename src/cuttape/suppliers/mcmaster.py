"""
McMaster-Carr's Product Information API.

https://www.mcmaster.com/help/api/

The account must be approved by McMaster-Carr, and it can read only the parts on its
subscription list, which has a limit McMaster-Carr does not publish. The API has no keyword
search, gives no stock and takes no orders.

The terms (https://www.mcmaster.com/termsandconditions/) ask for written consent before API
data is shared with a third party. Agents get these lookups only once the user has set
`agents` in the config for that reason.

Credentials go beside DigiKey's: `mcmaster_username`, `mcmaster_password`,
`mcmaster_certificate_password`, and `mcmaster_certificate.pem` with the client certificate and
its key. `openssl pkcs12 -in FILE.pfx -out mcmaster_certificate.pem` converts a .pfx file.
"""

from __future__ import annotations

import json
import ssl
import time
from datetime import datetime
from http import HTTPStatus
from typing import TYPE_CHECKING, Any

from cuttape import model
from cuttape.errors import Code, SupplierError
from cuttape.state import Limits
from cuttape.suppliers.base import TokenCache
from cuttape.transport import ARRAY_KEY, Effect, Endpoint, urllib_send

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from cuttape.config import Config
    from cuttape.transport import Request, Response, Transport

NAME = "mcmaster"
_BASE = "https://api.mcmaster.com/v1"


class Api(Endpoint):
    """
    The requests this module can make.
    """

    LOGIN = ("POST", f"{_BASE}/login", Effect.READ)
    PRODUCT = ("GET", f"{_BASE}/products/{{number}}", Effect.READ)
    PRICE = ("GET", f"{_BASE}/products/{{number}}/price", Effect.READ)
    CAD = ("GET", f"{_BASE}/cad/{{path}}", Effect.READ)
    DATASHEET = ("GET", f"{_BASE}/datasheets/{{path}}", Effect.READ)
    IMAGE = ("GET", f"{_BASE}/images/{{path}}", Effect.READ)
    SUBSCRIBE = ("PUT", f"{_BASE}/products", Effect.ACCOUNT)
    UNSUBSCRIBE = ("DELETE", f"{_BASE}/products", Effect.ACCOUNT)


# The links of a product give paths below /v1.
_FILES = {
    "/v1/cad/": (model.FileKind.CAD, Api.CAD),
    "/v1/datasheets/": (model.FileKind.DATASHEET, Api.DATASHEET),
    "/v1/images/": (model.FileKind.IMAGE, Api.IMAGE),
}
# McMaster-Carr publishes no numbers. These are a guess that keeps use by hand modest.
LIMITS = Limits(per_minute=20, per_day=500)
_MAX_NUMBER_CHARS = 20
# A token is renewed this long before it expires (seconds). They last 24 hours.
_RENEW_EARLY_S = 300.0


def classify(response: Response, retry_after_s: float | None) -> SupplierError | None:
    """
    The failure an answer reports. `ErrorMessage` tells the kinds of status 403 apart.
    """
    status = response.status
    if status < HTTPStatus.BAD_REQUEST:
        return None
    document = model.mapping(response.json())
    kind = model.text(document.get("ErrorMessage")) or ""
    said = model.text(document.get("ErrorDescription")) or kind
    code = {
        "LOGIN_FAILED": Code.AUTH,
        "EXPIRED_AUTHORIZATION_TOKEN": Code.AUTH,
        "NOT_SUBSCRIBED_TO_PRODUCT": Code.NOT_SUBSCRIBED,
    }.get(kind)
    if code is None and said.startswith("Invalid part number"):
        code = Code.NOT_FOUND
    if code is None:
        code = {  # by status
            HTTPStatus.UNAUTHORIZED: Code.AUTH,
            HTTPStatus.FORBIDDEN: Code.FORBIDDEN,
            HTTPStatus.NOT_FOUND: Code.NOT_FOUND,
            HTTPStatus.TOO_MANY_REQUESTS: Code.RATE_LIMITED,
        }.get(status, Code.REJECTED)
    return SupplierError(code, f"HTTP {status}: {said}".rstrip(": "), retry_after_s)


class CertificateSend:
    """
    Sends requests with the client certificate, which is read on the first one.
    """

    def __init__(self, config: Config) -> None:
        """
        The certificate is `mcmaster_certificate.pem` in the config directory.
        """
        self._config = config
        self._context: ssl.SSLContext | None = None

    def __call__(self, request: Request) -> Response:
        """
        One HTTP exchange, as `urllib_send`.
        """
        if self._context is None:
            path = self._config.private_file("mcmaster_certificate.pem")
            context = ssl.create_default_context()
            # Some servers ask for the certificate only after the handshake.
            context.post_handshake_auth = True
            try:
                context.load_cert_chain(
                    path, password=self._config.credential("mcmaster_certificate_password")
                )
            except (OSError, ValueError):
                raise SupplierError(
                    Code.NOT_CONFIGURED,
                    f"{path} does not hold a certificate and key that the password opens",
                ) from None
            self._context = context
        return urllib_send(request, self._context)


class McMaster:
    """
    Looks parts up at McMaster-Carr. Safe to use from several threads.
    """

    name = NAME
    label = "McMaster-Carr"

    def __init__(
        self, config: Config, transport: Transport, now: Callable[[], float] = time.time
    ) -> None:
        """
        `now` is the clock, in Unix time.
        """
        self._config = config
        self._transport = transport
        self._now = now
        self._tokens = TokenCache(
            config.state_dir / "mcmaster_token.json",
            self._login,
            renew_early_s=_RENEW_EARLY_S,
            now=now,
        )

    def part(self, number: str) -> model.Matches:
        """
        The part numbered `number`, which has to be on the account's subscription list.
        """
        number = _valid(number)
        try:
            product = self._product(number)
        except SupplierError as e:
            if e.code is not Code.NOT_FOUND:
                raise
            return self._matches([], ["McMaster-Carr has no part with this number."])
        prices: list[dict[str, Any]] = []
        if any(link.get("Key") == "Price" for link in model.mappings(product.get("Links"))):
            answer = self._call(Api.PRICE, number=number)
            prices = model.mappings(answer.get(ARRAY_KEY))
        replacement = _replacement(product)
        return self._matches([_part(product, number, prices)], [replacement] if replacement else [])

    def files(self, number: str) -> model.PartFiles:
        """
        The CAD files, datasheets and images of a part.
        """
        number = _valid(number)
        links = model.mappings(self._product(number).get("Links"))
        found = [
            model.RemoteFile(kind, str(link.get("Key")), path=path)
            for link in links
            if (path := model.text(link.get("Value")))
            for prefix, (kind, _) in _FILES.items()
            if path.startswith(prefix)
        ]
        return model.PartFiles(number, [], found)

    def fetch(self, file: model.RemoteFile) -> Response:
        """
        The content of a file that `files` gave.
        """
        for prefix, (_, endpoint) in _FILES.items():
            if file.path and file.path.startswith(prefix):
                return self._raw(endpoint, path=file.path.removeprefix(prefix))
        raise SupplierError(Code.BAD_RESPONSE, "not a McMaster-Carr file")

    def subscribe(self, number: str) -> None:
        """
        Add a part to the account's list, whose size McMaster-Carr limits.
        """
        self._raw(Api.SUBSCRIBE, body=_named(_valid(number)))

    def unsubscribe(self, number: str) -> None:
        """
        Take a part off the account's list.
        """
        self._raw(Api.UNSUBSCRIBE, body=_named(_valid(number)))

    def _matches(self, parts: list[model.Part], notes: list[str]) -> model.Matches:
        return model.Matches(
            total_matches=len(parts),
            retrieved_at=model.timestamp(self._now()),
            may_be_stale_hours=None,
            # The API does not state one.
            currency=None,
            notes=notes,
            parts=parts,
        )

    def _product(self, number: str) -> dict[str, Any]:
        try:
            return self._call(Api.PRODUCT, number=number)
        except SupplierError as e:
            if e.code is not Code.NOT_SUBSCRIBED:
                raise
            raise SupplierError(
                e.code,
                f"{number} is not on the account's subscription list. Add it with: "
                f"cuttape subscribe {number}",
            ) from None

    def _call(
        self, endpoint: Api, *, number: str | None = None, body: bytes | None = None
    ) -> dict[str, Any]:
        document = self._raw(endpoint, number=number, body=body).json()
        if isinstance(document, list):
            return {ARRAY_KEY: document}
        if not isinstance(document, dict):
            raise SupplierError(Code.BAD_RESPONSE, "McMaster-Carr did not answer with JSON")
        return document

    def _raw(
        self,
        endpoint: Api,
        *,
        number: str | None = None,
        path: str | None = None,
        body: bytes | None = None,
    ) -> Response:
        """
        The answer to a call with the token.
        """

        def send(token: str) -> Response:
            headers = {"Authorization": f"Bearer {token}", "Accept": "*/*"}
            if body is not None:
                headers["Content-Type"] = "application/json"
            return self._transport.fetch(
                endpoint,
                classify,
                secrets=(*self._secrets(), token),
                number=number,
                path=path,
                headers=headers,
                body=body,
            )

        return self._tokens.use(self._config.credential("mcmaster_username"), send)

    def _secrets(self) -> Sequence[str]:
        return (
            self._config.credential("mcmaster_username"),
            self._config.credential("mcmaster_password"),
        )

    def _login(self) -> tuple[str, float]:
        """
        Log in once. A failed login is not repeated: too many lock the account out.
        """
        username, password = self._secrets()
        answer = self._transport.call(
            Api.LOGIN,
            classify,
            secrets=(username, password),
            headers={"Content-Type": "application/json"},
            body=json.dumps({"UserName": username, "Password": password}).encode(),
        )
        token = model.text(answer.get("AuthToken"))
        try:
            expires_at = datetime.fromisoformat(str(answer.get("ExpirationTS"))).timestamp()
        except ValueError:
            token = None
        if not token:
            raise SupplierError(Code.BAD_RESPONSE, "McMaster-Carr's login has no token")
        return token, expires_at


def _valid(number: str) -> str:
    """
    `number` in upper case. It goes into addresses, so nothing but letters and digits passes.
    """
    number = number.strip().upper()
    if not (number.isascii() and number.isalnum() and len(number) <= _MAX_NUMBER_CHARS):
        raise SupplierError(
            Code.INVALID_QUERY, "McMaster-Carr part numbers are letters and digits: 91290A115"
        )
    return number


def _named(number: str) -> bytes:
    return json.dumps({"URL": f"https://mcmaster.com/{number}"}).encode()


def _replacement(product: dict[str, Any]) -> str | None:
    """
    What McMaster-Carr suggests in place of a discontinued part, and how it differs.
    """
    links = {
        link.get("Key"): model.text(link.get("Value"))
        for link in model.mappings(product.get("Links"))
    }
    if not (address := links.get("SuggestedProduct")):
        return None
    differences = [
        f"{d.get('Attribute')} is {d.get('SuggestedProductValue')} "
        f"instead of {d.get('DiscontinuedProductValue')}"
        for d in model.mappings(product.get("SuggestedProductDifferences"))
    ]
    suggested = address.rstrip("/").rsplit("/", 1)[-1]
    return f"Discontinued. McMaster-Carr suggests {suggested}" + (
        f": {'; '.join(differences)}." if differences else "."
    )


def _part(product: dict[str, Any], asked: str, prices: list[dict[str, Any]]) -> model.Part:
    number = model.text(product.get("PartNumber")) or asked
    described = [model.text(product.get(k)) for k in ("FamilyDescription", "DetailDescription")]
    units = dict.fromkeys(model.text(entry.get("UnitOfMeasure")) for entry in prices)
    return model.Part(
        # McMaster-Carr does not name the maker, and the number is its own.
        manufacturer=None,
        manufacturer_part_number=None,
        description="; ".join(filter(None, described)) or None,
        stock=None,
        lead_time_days=None,
        lifecycle=model.text(product.get("ProductStatus")),
        product_url=f"https://www.mcmaster.com/{number}/",
        datasheet_url=None,
        # A price is for one unit, which can be a pack.
        offers=[_offer(number, unit, prices) for unit in units or [None]],
    )


def _offer(number: str, unit: str | None, prices: list[dict[str, Any]]) -> model.Offer:
    breaks = sorted(
        model.PriceBreak(quantity, model.price(entry.get("Amount")))
        for entry in prices
        if model.text(entry.get("UnitOfMeasure")) == unit
        and (quantity := model.positive(entry.get("MinimumQuantity")))
    )
    return model.Offer(
        supplier_part_number=number,
        packaging=unit,
        stock=None,
        min_order_quantity=breaks[0].quantity if breaks else None,
        order_multiple=None,
        marketplace=False,
        price_breaks=breaks,
    )
