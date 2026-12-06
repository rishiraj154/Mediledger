import hashlib, json, os, threading
from web3 import Web3
from . import database as db

BC_DIR = os.path.abspath(os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(__file__))), "..", "blockchain"))
PATIENT_SALT = os.getenv("PATIENT_SALT", "mediledger-salt-v1")

_lock = threading.Lock()
_state = {}
_wake_event = threading.Event()
_worker_started = False


def sha(data):
    """SHA-256 hex digest of canonical JSON."""
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


def patient_ref_bytes(patient_id):
    """Pseudonymous 32-byte reference for on-chain storage (no plaintext patient ID)."""
    return bytes(Web3.keccak(text=f"{PATIENT_SALT}:{patient_id}"))


def patient_ref_hex(patient_id):
    return "0x" + patient_ref_bytes(patient_id).hex()


def _contract():
    if "c" in _state:
        return _state["c"]
    try:
        w3 = Web3(Web3.HTTPProvider(os.getenv("RPC_URL", "http://127.0.0.1:8545"), request_kwargs={"timeout": 3}))
        if not w3.is_connected():
            raise RuntimeError("Hardhat node not running on 127.0.0.1:8545")
        with open(os.path.join(BC_DIR, "deployed.json"), encoding="utf-8") as f:
            addr = Web3.to_checksum_address(json.load(f)["address"])
        with open(os.path.join(BC_DIR, "artifacts/contracts/MediLedger.sol/MediLedger.json"), encoding="utf-8") as f:
            abi = json.load(f)["abi"]
        if not w3.eth.get_code(addr):
            raise RuntimeError("contract not found - redeploy it")
        _state["w3"], _state["c"], _state["addr"] = w3, w3.eth.contract(address=addr, abi=abi), addr
        return _state["c"]
    except Exception as e:
        print("[blockchain] unavailable:", e)
        return None


def record(event_type, patient_id, data_hash):
    """Anchor pseudonymous patientRef + bytes32 SHA-256 hash on-chain."""
    with _lock:
        c = _contract()
        if not c:
            return None, None
        try:
            w3 = _state["w3"]
            pref = patient_ref_bytes(patient_id)
            dhash = bytes.fromhex(data_hash)
            tx = c.functions.addEvent(event_type, pref, dhash).transact({"from": w3.eth.accounts[0]})
            rc = w3.eth.wait_for_transaction_receipt(tx, timeout=20)
            ev = c.events.NewEvent().process_receipt(rc)[0]["args"]
            return w3.to_hex(tx), int(ev["id"])
        except Exception as e:
            print("[blockchain] write failed:", e)
            _state.pop("c", None)
            return None, None


def get_event(event_id):
    with _lock:
        c = _contract()
        if not c:
            return None
        try:
            e = c.functions.getEvent(event_id).call()
            return {
                "id": e[0],
                "eventType": e[1],
                "patientRef": "0x" + bytes(e[2]).hex(),
                "dataHash": bytes(e[3]).hex(),
                "performedBy": e[4],
                "timestamp": e[5],
            }
        except Exception as e:
            print("[blockchain] read failed:", e)
            _state.pop("c", None)
            return None


def sync_pending(limit=25):
    """Anchor any unanchored chain_events rows in order. Returns count anchored."""
    rows = db.q(
        "SELECT id, event_type, patient_id, data_hash FROM chain_events WHERE tx_hash IS NULL ORDER BY id ASC LIMIT ?",
        (limit,),
    )
    anchored = 0
    for r in rows:
        tx, cid = record(r["event_type"], r["patient_id"], r["data_hash"])
        if not tx:
            break
        db.q("UPDATE chain_events SET tx_hash=?, chain_id=? WHERE id=?", (tx, cid, r["id"]), commit=True)
        anchored += 1
    return anchored


def enqueue_sync():
    _wake_event.set()


def start_worker():
    """Start background daemon that anchors chain_events asynchronously with retry."""
    global _worker_started
    with _lock:
        if _worker_started:
            return
        _worker_started = True

    def _loop():
        while True:
            _wake_event.wait(timeout=5.0)
            _wake_event.clear()
            try:
                while sync_pending(limit=20) > 0:
                    pass
            except Exception as e:
                print("[blockchain] worker error:", e)

    t = threading.Thread(target=_loop, daemon=True, name="chain-sync-worker")
    t.start()


def status():
    """Return blockchain node status and pending queue size."""
    pending = db.q("SELECT COUNT(*) c FROM chain_events WHERE tx_hash IS NULL", one=True)["c"]
    with _lock:
        c = _contract()
        if not c:
            return {"connected": False, "address": None, "block_number": None, "event_count": 0, "pending": pending}
        try:
            w3 = _state["w3"]
            return {
                "connected": True,
                "address": _state.get("addr"),
                "block_number": int(w3.eth.block_number),
                "event_count": int(c.functions.eventCount().call()),
                "pending": pending,
            }
        except Exception as e:
            print("[blockchain] status check failed:", e)
            _state.pop("c", None)
            return {"connected": False, "address": None, "block_number": None, "event_count": 0, "pending": pending}
