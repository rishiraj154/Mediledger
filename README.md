# MediLedger IoT
Secure patient monitoring records using IoT, cybersecurity and blockchain.

Simulated wearable sensors send heart-rate and temperature data (MQTT). A Flask backend authenticates users
(Admin / Doctor / Nurse), stores readings in SQLite, and anchors a SHA-256 hash of every reading, access event
and alert in a Solidity smart contract on a local Hardhat blockchain. Admins can re-verify any record against the chain.

## Requirements
Python 3.10+, Node.js 18/20/22 LTS, Git. Optional: Mosquitto MQTT broker (without it, the simulator falls back to HTTP).

## Quick Start (One-Click on Windows)
Double-click `start.bat` (or run `.\start.bat` from a terminal).

It automatically:
1. Creates `venv` and installs Python + Hardhat dependencies on first run
2. Starts the local Hardhat node and deploys `MediLedger.sol`
3. Preserves your SQLite database (`backend/mediledger.db`) across restarts (pass `-ResetDb` to `start.bat` / `start.ps1` for a clean reset)
4. Starts the Flask backend and sensor simulator
5. Opens http://127.0.0.1:5000 in your browser

Press `Q`, `Enter`, or `Ctrl+C` in the launcher window to stop all services cleanly (or run `stop.bat` to clean up any leftover background processes).

## Manual Run (4 terminals, from the project root)
```bash
# one-time setup
python -m venv venv
venv\Scripts\activate            # Windows  (macOS/Linux: source venv/bin/activate)
pip install -r requirements.txt
cd blockchain && npm install && cd ..

# Terminal 1 - local blockchain
cd blockchain && npx hardhat node

# Terminal 2 - deploy contract (writes blockchain/deployed.json)
cd blockchain && npx hardhat run scripts/deploy.js --network localhost

# Terminal 3 - backend (venv active)
cd backend && python app.py

# Terminal 4 - sensors (venv active)
cd sensors && python sensor_simulator.py
```
Open http://127.0.0.1:5000

IMPORTANT: restarting the Hardhat node wipes the chain. Re-run the deploy step, then restart the backend
and delete `mediledger.db` so database and chain stay in sync.

## Test logins
| Role | Username | Password | Permissions |
|---|---|---|---|
| Admin | admin | admin123 | add users, all data, blockchain logs + verification |
| Doctor | doctor1 | doc123 | assigned patients, live data, acknowledge alerts |
| Nurse | nurse1 | nurse123 | assigned patients (read-only) |

## Demo of tamper detection
Login as admin -> Blockchain tab -> click "Tamper (demo)" on a DATA row -> click "Verify": it shows TAMPERED.
Untouched rows show VERIFIED.

## Security notes
Password hashing (Werkzeug), session auth with CSRF protection and login rate limiting, role-based access on every API route, API key on the HTTP ingest endpoint, optional MQTT auth/TLS, pseudonymous `bytes32` patient references and `bytes32` SHA-256 hashes on-chain (zero plaintext PHI on the ledger), and HTML escaping in the UI.
Copy `.env.example` to `.env` before deployment to set `SECRET_KEY`, `SENSOR_API_KEY`, `PATIENT_SALT`, and `DEMO_MODE=0`.

## Tests & Docker
```bash
# Smart contract tests
cd blockchain && npx hardhat test

# Backend tests (from project root)
pytest -v tests/test_app.py

# Containerized stack (Hardhat + Mosquitto + Flask/Gunicorn)
docker compose up --build
```
