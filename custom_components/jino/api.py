from __future__ import annotations

import base64
import datetime
import html
import json
import re
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup


class BillingApiError(Exception):
    """Base API error."""


@dataclass(slots=True)
class JinoCredentials:
    login: str
    password: str


@dataclass(slots=True)
class NightscoutAccount:
    login: str
    password: str


def day(n: int) -> str:
    n = abs(int(n))
    if 11 <= (n % 100) <= 14:
        return "дней"
    last = n % 10
    if last == 1:
        return "день"
    if 2 <= last <= 4:
        return "дня"
    return "дней"


def time_to_pay(name: str, due_date: str, service_name: str = "Jino") -> tuple[str, int]:
    due = datetime.datetime.strptime(due_date, "%d.%m.%Y")
    now_ts = int(time.time())
    due_ts = int(due.timestamp()) + 10800
    days_left = (due_ts - now_ts) // 86400
    dword = day(days_left)

    if days_left == 0:
        msg = f"Сегодня срок оплаты {service_name} - {name}!"
    elif 0 < days_left <= 5:
        msg = f"Через {days_left} {dword} нужно оплатить {service_name} - {name}!"
    elif days_left < 0:
        msg = f"Просрочена оплата {service_name} - {name}!!!"
    else:
        msg = f"Все в порядке! Оплачивать {service_name} - {name} нужно через {days_left} {dword}."

    return msg, days_left


def normalize_date(date_str: str | None) -> str | None:
    if not date_str:
        return None

    date_str = date_str.strip()

    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", date_str):
        dt = datetime.datetime.strptime(date_str, "%Y-%m-%d")
        return dt.strftime("%d.%m.%Y")

    if re.fullmatch(r"\d{2}\.\d{2}\.\d{4}", date_str):
        return date_str

    return None


def slugify(value: str) -> str:
    value = value.lower().strip()
    value = value.replace("ё", "e")
    value = re.sub(r"[^a-z0-9а-я_-]+", "_", value, flags=re.IGNORECASE)
    value = re.sub(r"_+", "_", value)
    return value.strip("_")


def parse_nightscout_accounts(raw: str | list[dict[str, Any]] | None) -> list[NightscoutAccount]:
    if not raw:
        return []

    data = raw
    if isinstance(raw, str):
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as err:
            raise BillingApiError("Invalid Nightscout accounts JSON") from err

    if not isinstance(data, list):
        raise BillingApiError("Nightscout accounts must be a list")

    accounts: list[NightscoutAccount] = []
    for idx, item in enumerate(data):
        if not isinstance(item, dict):
            raise BillingApiError(f"Nightscout account #{idx + 1} must be an object")

        login = str(item.get("login") or "").strip()
        password = str(item.get("password") or "")

        if not login or not password:
            raise BillingApiError("Nightscout account must include login and password")

        accounts.append(NightscoutAccount(login=login, password=password))

    return accounts


class JinoDomainsClient:
    CP_URL = "https://cp.jino.ru/"
    GRAPHQL_URL = "https://graphql2.jino.ru/user/"
    REFERER = "https://cp.jino.ru/"

    LIST_DOMAINS_QUERY = """
    query ListDomains($first: Int, $after: String, $sort: [UserDomainSortEnum!]) {
      me {
        domain(first: $first, after: $after, sort: $sort) {
          edges {
            node {
              id
              domain
              rawDomain
            }
            cursor
          }
          pageInfo {
            hasNextPage
            endCursor
          }
        }
      }
    }
    """

    DOMAIN_INFO_QUERY = """
    query DomainAdditionalInfo ($id: ID!) {
      node(id: $id) {
        ... on UserDomain {
          id
          domain
          renewal {
            autorenewalEnabled
            expireDate
            isExpired
            expiring
            renewalCost
            renewalAvailable
            canBeRenewedFromBalance
          }
          whoisData {
            expireDate
          }
        }
      }
    }
    """

    BALANCE_QUERY = """
    query GetBalance {
      me {
        funds
        realFunds
        bonusFunds
        billingData {
          paymentsCount
          expirationDays
          expirationDate
          expirationLabel
          minPayment
          minPersonPayment
          minOrgPayment
          maxPayment
          autoinvoiceEnabled
        }
      }
    }
    """

    def __init__(self, credentials: JinoCredentials, timeout: int = 30) -> None:
        self._credentials = credentials
        self._timeout = timeout
        self._session = requests.Session()

        # Важно для HassWP/Windows: не брать HTTP_PROXY/HTTPS_PROXY из окружения.
        self._session.trust_env = False

        self._session.headers.update(
            {
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/148.0.0.0 Safari/537.36"
                ),
                "Accept-Language": "ru,en-US;q=0.9,en;q=0.8",
            }
        )

    def _get_login_page(self) -> tuple[str, str]:
        response = self._session.get(
            self.CP_URL,
            timeout=self._timeout,
            allow_redirects=True,
        )
        response.raise_for_status()
        return response.url, response.text

    @staticmethod
    def _extract_form_action(html_text: str, base_url: str) -> str:
        match = re.search(
            r'<form[^>]*action=["\']([^"\']+)["\']',
            html_text,
            re.IGNORECASE | re.DOTALL,
        )

        if not match:
            return base_url

        action = html.unescape(match.group(1).strip())

        # Критично: собираем action относительно реального login_url,
        # а не относительно захардкоженного https://login.jino.ru
        return urljoin(base_url, action)

    @staticmethod
    def _extract_inputs_from_html(html_text: str) -> dict[str, str]:
        payload: dict[str, str] = {}

        input_pattern = re.compile(r"<input\b([^>]*)>", re.IGNORECASE | re.DOTALL)
        attr_pattern = re.compile(
            r'([a-zA-Z_:][-a-zA-Z0-9_:.]*)\s*=\s*["\']([^"\']*)["\']',
            re.IGNORECASE | re.DOTALL,
        )

        for input_match in input_pattern.finditer(html_text):
            attrs_raw = input_match.group(1)
            attrs = {k.lower(): html.unescape(v) for k, v in attr_pattern.findall(attrs_raw)}

            name = attrs.get("name")
            if not name:
                continue

            payload[name] = attrs.get("value", "")

        return payload

    @staticmethod
    def _extract_data_form_payload(html_text: str) -> dict[str, str]:
        payload: dict[str, str] = {}

        match = re.search(
            r'data-form=["\']([^"\']+)["\']',
            html_text,
            re.IGNORECASE | re.DOTALL,
        )
        if not match:
            return payload

        raw_data_form = html.unescape(match.group(1))

        try:
            data_form = json.loads(raw_data_form)
        except json.JSONDecodeError:
            return payload

        for field in data_form.get("fields", []):
            name = field.get("name")
            if not name:
                continue
            payload[name] = field.get("value") if field.get("value") is not None else ""

        return payload

    @staticmethod
    def _is_retryable_error(err: Exception) -> bool:
        if isinstance(err, (requests.exceptions.Timeout, requests.exceptions.ConnectionError)):
            return True

        if isinstance(err, requests.exceptions.HTTPError):
            response = err.response
            if response is None:
                return False
            return response.status_code in (500, 502, 503, 504)

        return False

    def authenticate(self) -> None:
        try:
            self._authenticate_nuxt()
        except requests.RequestException as err:
            status = err.response.status_code if err.response is not None else None
            raise BillingApiError(
                f"Jino authentication HTTP/network error ({status or type(err).__name__})"
            ) from None
        except (ValueError, TypeError, KeyError) as err:
            raise BillingApiError("Jino authentication response format changed") from None

    def _authenticate_nuxt(self) -> None:
        login_url, html_text = self._get_login_page()
        parsed = urlparse(login_url)
        if parsed.scheme != "https" or parsed.hostname != "auth.jino.ru":
            raise BillingApiError("Jino unexpected login host")
        script = BeautifulSoup(html_text, "html.parser").find("script", id="__NUXT_DATA__")
        if script is None:
            raise BillingApiError("Jino Nuxt login data not found")
        data = json.loads(script.get_text())
        if not isinstance(data, list):
            raise BillingApiError("Jino unexpected Nuxt data format")

        def resolve(ref):
            if type(ref) is int:
                return data[ref] if 0 <= ref < len(data) else None
            return ref

        config = next((item for item in data if isinstance(item, dict)
                       and "csrf" in item and "ticket" in item), None)
        if config is None:
            raise BillingApiError("Jino login configuration not found")
        csrf = resolve(config["csrf"])
        ticket = resolve(config["ticket"])
        captcha = resolve(config.get("captcha"))
        if not isinstance(csrf, str) or not csrf or not isinstance(ticket, str) or not ticket:
            raise BillingApiError("Jino missing CSRF or ticket")
        if captcha is not None:
            raise BillingApiError("Jino CAPTCHA requires browser interaction")
        response = self._session.post(
            "https://auth.jino.ru/api/login",
            json={"r": ticket, "login": self._credentials.login,
                  "password": self._credentials.password},
            headers={"Accept": "application/json", "Content-Type": "application/json",
                     "Origin": "https://auth.jino.ru", "Referer": login_url,
                     "x-csrf-token": csrf},
            timeout=self._timeout, allow_redirects=False,
        )
        response.raise_for_status()
        result = response.json()
        if not isinstance(result, dict):
            raise BillingApiError("Jino unexpected login response")
        if result.get("error") or not result.get("redirect"):
            raise BillingApiError("Jino login rejected or additional verification required")
        redirect = urljoin(login_url, result["redirect"])
        # Follow only the expected HTTPS authorization hosts.
        for _ in range(12):
            parsed = urlparse(redirect)
            if parsed.scheme != "https" or parsed.hostname not in (
                "auth.jino.ru", "login2.jino.ru", "cp.jino.ru", "login.jino.ru"
            ):
                raise BillingApiError("Jino unexpected authorization redirect")
            response = self._session.get(redirect, timeout=self._timeout, allow_redirects=False)
            response.raise_for_status()
            if response.is_redirect:
                redirect = urljoin(response.url, response.headers["Location"])
                continue
            break
        else:
            raise BillingApiError("Jino too many authorization redirects")
        if not self._session.cookies.get("jino_logged_in", domain="cp.jino.ru"):
            raise BillingApiError("Jino authenticated session not created")
        self._get_access_token()

    def _get_access_token(self) -> str:
        token = next((cookie.value for cookie in self._session.cookies
                      if cookie.name == "jino_access"
                      and cookie.domain.lstrip(".") == "cp.jino.ru"), None)
        if not token:
            raise BillingApiError("Jino access token not found")
        return token

    def _build_headers(self) -> dict[str, str]:
        return {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self._get_access_token()}",
            "Origin": "https://cp.jino.ru",
            "Referer": self.REFERER,
        }

    def _gql(
        self,
        query: str,
        variables: dict[str, Any] | None = None,
        operation_name: str | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "query": query,
            "variables": variables or {},
        }
        if operation_name:
            payload["operationName"] = operation_name

        last_error: Exception | None = None

        for attempt in range(3):
            try:
                response = self._session.post(
                    self.GRAPHQL_URL,
                    headers=self._build_headers(),
                    json=payload,
                    timeout=self._timeout,
                    allow_redirects=False,
                )
                if response.is_redirect:
                    raise BillingApiError("Jino unexpected GraphQL redirect")
                response.raise_for_status()

                data = response.json()
                if data.get("errors"):
                    raise BillingApiError("Jino GraphQL returned errors")

                return data

            except (
                requests.exceptions.Timeout,
                requests.exceptions.ConnectionError,
                requests.exceptions.HTTPError,
            ) as err:
                last_error = err

                if not self._is_retryable_error(err):
                    raise BillingApiError("Jino GraphQL HTTP/network error") from None

                if attempt < 2:
                    time.sleep(attempt + 1)

        if last_error is not None:
            raise BillingApiError("Jino GraphQL unavailable after retries") from None

        raise BillingApiError("Jino GraphQL request failed without details")

    def get_balance_info(self) -> dict[str, Any]:
        result = self._gql(self.BALANCE_QUERY, operation_name="GetBalance")
        me = result["data"]["me"]
        if not isinstance(me, dict) or me.get("funds") is None:
            raise BillingApiError("Jino GraphQL account data unavailable")
        billing = me.get("billingData") or {}

        expire_date = normalize_date(billing.get("expirationDate"))
        message = None
        days_left = None
        if expire_date:
            message, days_left = time_to_pay("balance", expire_date, "Jino")

        return {
            "funds": me.get("funds"),
            "real_funds": me.get("realFunds"),
            "bonus_funds": me.get("bonusFunds"),
            "payments_count": billing.get("paymentsCount"),
            "expiration_days": billing.get("expirationDays"),
            "expiration_date": expire_date,
            "expiration_label": billing.get("expirationLabel"),
            "min_payment": billing.get("minPayment"),
            "min_person_payment": billing.get("minPersonPayment"),
            "min_org_payment": billing.get("minOrgPayment"),
            "max_payment": billing.get("maxPayment"),
            "autoinvoice_enabled": billing.get("autoinvoiceEnabled"),
            "days_left": days_left,
            "message": message,
        }

    def get_domains(self) -> list[dict[str, Any]]:
        result = self._gql(
            self.LIST_DOMAINS_QUERY,
            variables={"first": 100, "sort": ["DOMAIN_ASC"]},
            operation_name="ListDomains",
        )

        edges = result["data"]["me"]["domain"]["edges"]
        domains: list[dict[str, Any]] = []

        for edge in edges:
            node = edge["node"]
            domain_id = node["id"]

            info = self._gql(
                self.DOMAIN_INFO_QUERY,
                variables={"id": domain_id},
                operation_name="DomainAdditionalInfo",
            )["data"]["node"]

            renewal = info.get("renewal") or {}
            whois = info.get("whoisData") or {}
            expire_date = normalize_date(renewal.get("expireDate") or whois.get("expireDate"))

            message = None
            days_left = None
            if expire_date:
                message, days_left = time_to_pay(info["domain"], expire_date, "Jino")

            domains.append(
                {
                    "domain": info["domain"],
                    "expire_date": expire_date,
                    "autorenewal_enabled": renewal.get("autorenewalEnabled"),
                    "is_expired": renewal.get("isExpired"),
                    "expiring": renewal.get("expiring"),
                    "renewal_cost": renewal.get("renewalCost"),
                    "renewal_available": renewal.get("renewalAvailable"),
                    "can_be_renewed_from_balance": renewal.get("canBeRenewedFromBalance"),
                    "days_left": days_left,
                    "message": message,
                }
            )

        return domains

    def get_all(self) -> dict[str, Any]:
        return {
            "balance": self.get_balance_info(),
            "domains": self.get_domains(),
        }


class NightscoutEasyClient:
    CP_URL = "https://cp.nightscout-easy.ru/"
    AUTH_BASE = "https://auth.nightscout-easy.ru"
    NIGHTSCOUT_GRAPHQL_URL = "https://graphql.nightscout-easy.ru/user/"

    NIGHTSCOUT_ACCOUNTS_QUERY = """
    query NightscoutAccounts {
      me {
        nightscoutAccounts {
          nodes {
            id
            name
            blocked
            paidTill
            __typename
          }
          __typename
        }
        __typename
      }
    }
    """

    NIGHTSCOUT_PRICES_QUERY = """
    query NightscoutPrices($noPromo: Boolean, $nightscoutId: ID) {
      nightscout {
        prices(noPromo: $noPromo, nightscoutId: $nightscoutId) {
          months
          price
          basePrice
          promo
          __typename
        }
        __typename
      }
    }
    """

    def __init__(self, account: NightscoutAccount, timeout: int = 30) -> None:
        self._account = account
        self._timeout = timeout
        self._session = requests.Session()

        # Чтобы Nightscout тоже не зависел от системного proxy.
        self._session.trust_env = False

        self._session.headers.update(
            {
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/147.0.0.0 Safari/537.36"
                )
            }
        )
        self._accounts_cache: list[dict[str, Any]] | None = None
        self._current_account_cache: dict[str, Any] | None = None
        self._prices_cache: dict[str, list[dict[str, Any]]] = {}
        self._current_cp_url: str | None = None

    def _get_login_page(self) -> tuple[str, str]:
        response = self._session.get(self.CP_URL, timeout=self._timeout, allow_redirects=True)
        response.raise_for_status()
        return response.url, response.text

    def authenticate(self) -> None:
        """Authenticate through Nuxt and complete Keycloak redirects."""
        self._session.cookies.clear()
        self._accounts_cache = None
        self._current_account_cache = None
        self._prices_cache.clear()
        self._current_cp_url = None
        try:
            self._authenticate_nuxt()
        except requests.RequestException as err:
            status = err.response.status_code if err.response is not None else None
            raise BillingApiError(
                f"Nightscout authentication HTTP/network error ({status or type(err).__name__})"
            ) from None
        except (ValueError, TypeError, KeyError, AttributeError) as err:
            raise BillingApiError("Nightscout authentication response format changed") from None

    def _authenticate_nuxt(self) -> None:
        login_url, html_text = self._get_login_page()
        parsed = urlparse(login_url)
        if parsed.scheme != "https" or parsed.hostname != "auth.nightscout-easy.ru":
            raise BillingApiError("Nightscout unexpected login host")
        script = BeautifulSoup(html_text, "html.parser").find("script", id="__NUXT_DATA__")
        if script is None:
            raise BillingApiError("Nightscout Nuxt login data not found")
        data = json.loads(script.get_text())
        if not isinstance(data, list):
            raise BillingApiError("Nightscout unexpected Nuxt data format")

        def resolve(ref):
            if type(ref) is int:
                return data[ref] if 0 <= ref < len(data) else None
            return ref

        config = next((item for item in data if isinstance(item, dict)
                       and "csrf" in item and "ticket" in item), None)
        if config is None:
            raise BillingApiError("Nightscout login configuration not found")
        csrf = resolve(config["csrf"])
        ticket = resolve(config["ticket"])
        if not isinstance(csrf, str) or not csrf or not isinstance(ticket, str) or not ticket:
            raise BillingApiError("Nightscout missing CSRF or ticket")
        if resolve(config.get("captcha")) is not None:
            raise BillingApiError("Nightscout CAPTCHA requires browser interaction")
        response = self._session.post(
            f"{self.AUTH_BASE}/api/login",
            json={"r": ticket, "login": self._account.login, "password": self._account.password},
            headers={"Accept": "application/json", "Content-Type": "application/json",
                     "Origin": self.AUTH_BASE, "Referer": login_url, "x-csrf-token": csrf},
            timeout=self._timeout, allow_redirects=False,
        )
        response.raise_for_status()
        result = response.json()
        if not isinstance(result, dict) or result.get("error") or not isinstance(result.get("redirect"), str) or not result["redirect"]:
            raise BillingApiError("Nightscout login rejected or additional verification required")
        redirect = urljoin(login_url, result["redirect"])
        for _ in range(20):
            parsed = urlparse(redirect)
            if parsed.scheme != "https" or parsed.hostname not in (
                "cp.nightscout-easy.ru", "auth.nightscout-easy.ru", "login2.jino.ru",
                "login.jino.ru", "auth.jino.ru",
            ) or parsed.username or parsed.password or parsed.port not in (None, 443):
                raise BillingApiError("Nightscout unexpected authorization redirect")
            response = self._session.get(redirect, timeout=self._timeout, allow_redirects=False)
            response.raise_for_status()
            if response.is_redirect:
                redirect = urljoin(response.url, response.headers["Location"])
                continue
            break
        else:
            raise BillingApiError("Nightscout too many authorization redirects")
        if urlparse(response.url).hostname != "cp.nightscout-easy.ru":
            raise BillingApiError("Nightscout authorization did not return to control panel")
        self._current_cp_url = response.url
        self._get_bearer_token()

    @staticmethod
    def extract_account_slug(url: str) -> str | None:
        match = re.search(r"/ru/([a-zA-Z0-9]+)/?", url)
        if match:
            return match.group(1)
        return None

    @staticmethod
    def make_nightscout_graphql_id(slug: str) -> str:
        raw = f"NightscoutAccount:{slug}"
        return base64.b64encode(raw.encode("utf-8")).decode("ascii")

    @staticmethod
    def normalize_api_date(date_str: str | None) -> str | None:
        if not date_str:
            return None

        date_str = date_str.strip()

        for fmt in ("%Y-%m-%d", "%d.%m.%Y", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M:%S%z"):
            try:
                dt = datetime.datetime.strptime(date_str, fmt)
                return dt.strftime("%d.%m.%Y")
            except ValueError:
                continue

        return None

    def _get_bearer_token(self) -> str:
        for cookie in self._session.cookies:
            if (cookie.name == "auth._token.keycloak"
                    and cookie.domain.lstrip(".") == "cp.nightscout-easy.ru"
                    and not cookie.is_expired() and cookie.value):
                token = cookie.value.strip()
                if token.lower().startswith("bearer "):
                    token = token[7:].strip()
                if token.count(".") == 2 and all(token.split(".")):
                    return token
        raise BillingApiError("Nightscout bearer token not found in session cookies")

    def _gql(
        self,
        query: str,
        variables: dict[str, Any] | None = None,
        operation_name: str | None = None,
    ) -> dict[str, Any]:
        token = self._get_bearer_token()

        payload: dict[str, Any] = {
            "query": query,
            "variables": variables or {},
        }
        if operation_name:
            payload["operationName"] = operation_name

        response = self._session.post(
            self.NIGHTSCOUT_GRAPHQL_URL,
            headers={
                "Accept": "*/*",
                "Content-Type": "application/json",
                "Authorization": f"Bearer {token}",
                "Origin": "https://cp.nightscout-easy.ru",
                "Referer": "https://cp.nightscout-easy.ru/",
            },
            json=payload,
            timeout=self._timeout,
        )
        response.raise_for_status()

        data = response.json()
        if data.get("errors"):
            raise BillingApiError(json.dumps(data["errors"], ensure_ascii=False))

        return data

    def get_accounts(self) -> list[dict[str, Any]]:
        if self._accounts_cache is not None:
            return self._accounts_cache

        result = self._gql(
            self.NIGHTSCOUT_ACCOUNTS_QUERY,
            variables={},
            operation_name="NightscoutAccounts",
        )
        self._accounts_cache = result["data"]["me"]["nightscoutAccounts"]["nodes"]
        return self._accounts_cache

    def get_current_account(self) -> dict[str, Any]:
        if self._current_account_cache is not None:
            return self._current_account_cache

        accounts = self.get_accounts()
        if not accounts:
            raise BillingApiError("Nightscout accounts not found")

        if len(accounts) == 1:
            self._current_account_cache = accounts[0]
            return self._current_account_cache

        slug = self.extract_account_slug(self._current_cp_url or "")
        if slug:
            expected_id = self.make_nightscout_graphql_id(slug)
            for account in accounts:
                if account.get("id") == expected_id:
                    self._current_account_cache = account
                    return self._current_account_cache

        for account in accounts:
            account_name = str(account.get("name") or "").lower()
            if self._account.login.lower() in account_name:
                self._current_account_cache = account
                return self._current_account_cache

        self._current_account_cache = accounts[0]
        return self._current_account_cache

    def get_prices(self, nightscout_id: str) -> list[dict[str, Any]]:
        if nightscout_id in self._prices_cache:
            return self._prices_cache[nightscout_id]

        result = self._gql(
            self.NIGHTSCOUT_PRICES_QUERY,
            variables={
                "noPromo": True,
                "nightscoutId": nightscout_id,
            },
            operation_name="NightscoutPrices",
        )

        prices = result["data"]["nightscout"]["prices"]
        self._prices_cache[nightscout_id] = prices
        return prices

    def get_info(self) -> dict[str, Any]:
        account = self.get_current_account()

        name = account.get("name")
        blocked = account.get("blocked")
        expire_date = self.normalize_api_date(account.get("paidTill"))
        nightscout_id = account.get("id")

        year_cost = None
        if nightscout_id:
            prices = self.get_prices(nightscout_id)
            for item in prices:
                if item.get("months") == 12:
                    year_cost = item.get("price")
                    break

        message = None
        days_left = None
        if name and expire_date:
            message, days_left = time_to_pay(name, expire_date, "Nightscout")

        return {
            "name": name,
            "blocked": blocked,
            "expire_date": expire_date,
            "year_cost": year_cost,
            "days_left": days_left,
            "message": message,
        }