import os
from app import create_app

app = create_app()

# KODE LAMA — dipertahankan sebagai referensi
# if __name__ == "__main__":
#     app.run(debug=True, port=5000)

if __name__ == "__main__":
    host = os.getenv("FLASK_HOST", "0.0.0.0")
    port = int(os.getenv("FLASK_PORT", "5000"))
    debug = os.getenv("FLASK_DEBUG", "false").lower() == "true"
    app.run(host=host, port=port, debug=debug)
