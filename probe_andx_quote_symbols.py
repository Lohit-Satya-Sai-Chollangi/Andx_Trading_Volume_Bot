import os
from dotenv import load_dotenv

from andx_api import ANDX, APIError

load_dotenv()

api = ANDX(
    os.environ.get("ANDX_USER_NAME", ""),
    os.environ.get("ANDX_TOKEN", ""),
    os.environ.get("ANDX_API_KEY", ""),
    os.environ.get("ANDX_API_SECRET", ""),
    os.environ.get("ANDX_PASSPHRASE", ""),
)

symbols = [
    "BTC", "ETH", "SOL", "XRP", "DOGE", "LINK", "AVAX",
    "LTC", "ADA", "DOT", "SUI", "APT", "PEPE", "BONK"
]

valid = []

for symbol in symbols:
    try:
        quote = api.get_quote(symbol, "USDT", "20.00")
        price = quote.get("visible_price")
        buy_amount = quote.get("buy_currency_amount")
        valid.append(symbol)
        print(f"{symbol:8s} OK price={price} buy_amount={buy_amount}")
    except Exception as e:
        print(f"{symbol:8s} FAIL {e}")

print("\nValid ANDX quote symbols:")
print(valid)