"""ANDX API client.

This file handles all direct communication with ANDX:

1. Getting quotes
2. Placing instant buy/sell orders
3. Reading balances
4. Checking order status
5. Reading trade history
6. Discovering all available tickers/markets

CHANGES IN THIS VERSION (vs your previous andx_api.py):
- Client-side rate throttle: ANDX allows ~60 requests/minute. Every
  request now passes through a shared throttle that enforces a minimum
  gap between calls, so a busy cycle physically cannot trigger 429s.
- get_balances(): fetch ALL currency balances in ONE request. The old
  pattern (get_available per symbol) spent one request per symbol per
  cycle -- with a dynamic symbol universe that alone could eat most of
  the rate budget. main.py now calls this once per cycle.
"""

import hashlib
import hmac
import json
import time

import requests


class APIError(Exception):
    """Raised when ANDX returns an error or the API response is invalid."""


class ANDX:
    """ANDX instant-trade and account client."""

    BASE = "https://platform.andx.one"

    # ANDX allows ~60 requests/minute. 1.1s spacing keeps us safely under
    # even when retries add extra calls.
    MIN_REQUEST_INTERVAL = 1.1

    def __init__(self, user, token, key="", secret="", passphrase="", timeout=15):
        self.user = user
        self.token = token
        self.key = key
        self.secret = secret
        self.passphrase = passphrase
        self.timeout = timeout
        self.session = requests.Session()
        self._last_request_time = 0.0

    def _throttle(self):
        """Enforce minimum spacing between ANDX requests (rate-limit safety)."""
        elapsed = time.monotonic() - self._last_request_time
        if elapsed < self.MIN_REQUEST_INTERVAL:
            time.sleep(self.MIN_REQUEST_INTERVAL - elapsed)
        self._last_request_time = time.monotonic()

    def _request_with_retry(self, method, url, retries=3, **kwargs):
        """Send a request with throttling and retry handling."""
        for attempt in range(1, retries + 1):
            try:
                self._throttle()
                response = self.session.request(
                    method,
                    url,
                    timeout=self.timeout,
                    **kwargs,
                )

                if response.status_code in (429, 500, 503):
                    raise APIError(f"Temporary ANDX error HTTP {response.status_code}")

                return response

            except (requests.RequestException, APIError) as error:
                if attempt == retries:
                    raise

                print(f"ANDX request retry {attempt}/{retries}: {error}")
                # 429 means we're going too fast -- back off harder than
                # for ordinary network blips.
                backoff = 5.0 * attempt if "429" in str(error) else 1.5 * attempt
                time.sleep(backoff)

    def _post(self, path, payload):
        """Send token-signed POST request (trading endpoints)."""
        body = json.dumps(payload)
        ts = str(int(time.time() * 1000))

        sign = hmac.new(
            self.token.encode(),
            (self.user + ts + body).encode(),
            hashlib.sha256,
        ).hexdigest().upper()

        headers = {
            "access-user": self.user,
            "access-timestamp": ts,
            "access-sign": sign,
            "Content-Type": "application/json",
        }

        response = self._request_with_retry(
            "POST",
            self.BASE + path,
            data=body,
            headers=headers,
        )

        if response.status_code == 401:
            raise APIError("ANDX token expired or unauthorized 401")

        response.raise_for_status()
        result = response.json()

        if result.get("status") != "success":
            raise APIError(f"{path} -> {result.get('reason')}")

        return result["data"]

    def _get(self, path):
        """Send API-key-signed GET request (account endpoints)."""
        ts = str(time.time())
        msg = self.key + self.user + self.passphrase + ts + "{}"

        sign = hmac.new(
            self.secret.encode(),
            msg.encode(),
            hashlib.sha256,
        ).hexdigest().upper()

        headers = {
            "ACCESS-KEY": self.key,
            "ACCESS-USER": self.user,
            "ACCESS-PASSPHRASE": self.passphrase,
            "ACCESS-TIMESTAMP": ts,
            "ACCESS-SIGN": sign,
            "content-type": "application/json",
        }

        response = self._request_with_retry(
            "GET",
            self.BASE + path,
            headers=headers,
        )

        if response.status_code == 401:
            raise APIError("ANDX API key unauthorized 401")

        response.raise_for_status()
        result = response.json()

        if result.get("status") != "success":
            raise APIError(f"{path} -> {result.get('reason')}")

        return result["data"]

    def _public_get(self, path):
        """Send public (unauthenticated) GET request."""
        response = self._request_with_retry(
            "GET",
            self.BASE + path,
        )

        response.raise_for_status()
        result = response.json()

        if result.get("status") != "success":
            raise APIError(f"{path} -> {result.get('reason')}")

        return result.get("data", [])

    def get_tickers(self):
        """Get all available ANDX ticker/market data (public endpoint).

        main.py uses this to discover every tradable USDT pair instead of
        relying on a hardcoded symbol list.
        """
        return self._public_get("/api/v1/ticker/")

    def get_quote(self, buy_code, sell_code, sell_amount):
        """Get a conversion quote."""
        return self._post(
            "/p/v1/order/get_depth_limits_and_amounts/",
            {
                "buy_currency_code": buy_code,
                "sell_currency_code": sell_code,
                "sell_currency_amount": sell_amount,
            },
        )

    def place_instant_order(
        self,
        buy_code,
        sell_code,
        sell_amount,
        buy_amount,
        visible_price,
    ):
        """Place an instant order using values from a fresh quote."""
        return self._post(
            "/p/v1/order/instant_order/",
            {
                "buy_currency_code": buy_code,
                "sell_currency_code": sell_code,
                "sell_amount": sell_amount,
                "buy_amount": buy_amount,
                "visible_price": visible_price,
                "depth_order": True,
                "with_bonus": False,
                "with_stake": False,
            },
        )

    def get_trade_history(self, date_range="DAY", page_number=1, account_name="Main"):
        """Get executed trade history ("DAY" = rolling ~24h window)."""
        return self._post(
            "/p/v1/order/trade_history/",
            {
                "filter_options": {
                    "date_range": date_range,
                    "page_number": page_number,
                    "account_name": account_name,
                }
            },
        )

    def get_balances(self, account="Main"):
        """Get ALL currency balances in one request.

        Returns {currency_code: available_balance_float}.

        This replaces calling get_available() once per symbol -- with a
        dynamic universe that pattern would burn one rate-limited request
        per symbol per cycle for information one request already contains.
        """
        data = self._get(f"/api/v1/balance/{account}/")
        balances = data.get("balances", {})

        out = {}
        for code, entry in balances.items():
            out[code] = float((entry or {}).get("available_balance") or 0)
        return out

    def get_available(self, currency, account="Main"):
        """Get spendable balance for one currency (kept for compatibility)."""
        return self.get_balances(account).get(currency, 0.0)

    def get_order_status(self, order_number):
        """Get order status: F=Filled, C=Cancelled, R=Rejected, N=New, P=Partial."""
        data = self._get(f"/api/v1/order_status/{order_number}/")
        return data.get("order", {}).get("status", "?")