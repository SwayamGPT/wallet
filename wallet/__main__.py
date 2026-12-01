import os

from .server import serve

if __name__ == "__main__":
    serve(
        db_path=os.environ.get("WALLET_DB", "wallet.db"),
        host=os.environ.get("HOST", "127.0.0.1"),
        port=int(os.environ.get("PORT", "8000")),
    )
