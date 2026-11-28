# DEEPSLATE

Autonomous AI Software Engineering Platform.

## Local Backend Setup

1. **Create and activate a virtual environment** (from the repository root):
   ```powershell
   python -m venv .venv
   .\.venv\Scripts\Activate.ps1
   ```

2. **Install dependencies:**
   ```powershell
   pip install -r requirements.txt
   ```

3. **Configure environment variables:**
   Copy `.env.example` to `.env` in the **repository root**:
   ```powershell
   Copy-Item .env.example .env
   ```
   Set `JWT_SECRET_KEY` in `.env` to a cryptographically random string of **at least 32 characters** (required in all environments, including production):
   ```powershell
   python -c "import secrets; print(secrets.token_urlsafe(32))"
   ```
   > **Note:** `backend/config.py` loads `.env` relative to your current working directory, so always start the backend from the repository root (or export `JWT_SECRET_KEY` in your shell).

4. **Start the FastAPI server:**
   ```powershell
   uvicorn backend.main:app --reload
   ```
   - Health check: `GET http://localhost:8000/api/v1/health`
   - Swagger UI: `GET http://localhost:8000/docs`

5. **Run tests:**
   ```powershell
   python -m pytest -v
   ```
