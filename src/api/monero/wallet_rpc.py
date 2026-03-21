"""
monero/wallet_rpc.py
--------------------
Low-level JSON-RPC client for monero-wallet-rpc.

All calls are synchronous (blocking).  The wallet-rpc process must be
running before the Django server starts (see docker/monero/).

Official RPC reference:
  https://www.getmonero.org/resources/developer-guides/wallet-rpc.html

Usage
-----
    from api.monero.wallet_rpc import WalletRPC
    rpc = WalletRPC()
    rpc.open_wallet("coordinator")
    balance = rpc.get_balance()
"""

import logging
from decimal import Decimal
from typing import Any, Dict, List, Optional, Tuple

import requests
from decouple import config
from requests.auth import HTTPDigestAuth

logger = logging.getLogger(__name__)

# ─────────────────────────────────────────────────────────────────────────────
# Constants
# ─────────────────────────────────────────────────────────────────────────────

# 1 XMR = 1_000_000_000_000 piconero  (12 decimal places)
PICONERO = Decimal("1e-12")
XMR_DECIMALS = 12


def xmr_to_pico(xmr: Decimal) -> int:
    """Convert XMR (human-readable) to piconero (integer, wallet-rpc native)."""
    return int(xmr * Decimal(10**XMR_DECIMALS))


def pico_to_xmr(pico: int) -> Decimal:
    """Convert piconero integer to XMR Decimal."""
    return Decimal(pico) * PICONERO


# ─────────────────────────────────────────────────────────────────────────────
# WalletRPC client
# ─────────────────────────────────────────────────────────────────────────────

class WalletRPC:
    """
    Thin wrapper around monero-wallet-rpc's JSON-RPC 2.0 endpoint.

    Connection parameters are read from environment variables so they can
    be overridden per coordinator instance:

        XMR_WALLET_RPC_URL      e.g. http://127.0.0.1:18083/json_rpc
        XMR_WALLET_RPC_USER     wallet-rpc digest auth username
        XMR_WALLET_RPC_PASS     wallet-rpc digest auth password
    """

    def __init__(self) -> None:
        self.url = config("XMR_WALLET_RPC_URL", default="http://127.0.0.1:18083/json_rpc")
        user = config("XMR_WALLET_RPC_USER", default="")
        password = config("XMR_WALLET_RPC_PASS", default="")
        self.auth = HTTPDigestAuth(user, password) if user else None
        self._id = 0

    # ── Internal ──────────────────────────────────────────────────────────────

    def _call(self, method: str, params: Optional[Dict] = None) -> Dict[str, Any]:
        """
        Make a single JSON-RPC call.

        Raises
        ------
        RuntimeError
            If the RPC returns an error or the HTTP request fails.
        """
        self._id += 1
        payload = {
            "jsonrpc": "2.0",
            "id": str(self._id),
            "method": method,
        }
        if params:
            payload["params"] = params

        try:
            resp = requests.post(
                self.url,
                json=payload,
                auth=self.auth,
                timeout=config("XMR_RPC_TIMEOUT", cast=int, default=30),
            )
            resp.raise_for_status()
        except requests.RequestException as exc:
            logger.error("WalletRPC HTTP error [%s]: %s", method, exc)
            raise RuntimeError(f"WalletRPC HTTP error: {exc}") from exc

        data = resp.json()
        if "error" in data:
            logger.error("WalletRPC error [%s]: %s", method, data["error"])
            raise RuntimeError(f"WalletRPC error: {data['error']}")

        return data.get("result", {})

    # ── Wallet management ─────────────────────────────────────────────────────

    def open_wallet(self, filename: str, password: str = "") -> None:
        self._call("open_wallet", {"filename": filename, "password": password})

    def create_wallet(self, filename: str, password: str = "", language: str = "English") -> None:
        self._call("create_wallet", {"filename": filename, "password": password, "language": language})

    def close_wallet(self) -> None:
        self._call("close_wallet")

    def get_height(self) -> int:
        return self._call("get_height")["height"]

    # ── Balance ───────────────────────────────────────────────────────────────

    def get_balance(self, account_index: int = 0) -> Dict[str, Decimal]:
        """
        Returns dict with:
            total       - total XMR (including locked outputs)
            unlocked    - spendable XMR (fully confirmed)
        """
        result = self._call("get_balance", {"account_index": account_index})
        return {
            "total": pico_to_xmr(result["balance"]),
            "unlocked": pico_to_xmr(result["unlocked_balance"]),
        }

    # ── Subaddresses (bond / escrow addresses) ────────────────────────────────

    def create_address(self, account_index: int = 0, label: str = "") -> Dict[str, Any]:
        """
        Generate a new subaddress in the coordinator wallet.

        Returns
        -------
        dict with keys:
            address     - the new subaddress string
            address_index  - index within the account
        """
        result = self._call(
            "create_address",
            {"account_index": account_index, "label": label},
        )
        return {
            "address": result["address"],
            "address_index": result["address_index"],
        }

    def label_address(self, account_index: int, address_index: int, label: str) -> None:
        self._call(
            "label_address",
            {"index": {"major": account_index, "minor": address_index}, "label": label},
        )

    def get_address(self, account_index: int = 0, address_indices: Optional[List[int]] = None) -> List[Dict]:
        params: Dict = {"account_index": account_index}
        if address_indices is not None:
            params["address_index"] = address_indices
        result = self._call("get_address", params)
        return result.get("addresses", [])

    # ── Incoming transfer monitoring ──────────────────────────────────────────

    def get_transfers(
        self,
        incoming: bool = True,
        outgoing: bool = False,
        account_index: int = 0,
        subaddr_indices: Optional[List[int]] = None,
        min_height: Optional[int] = None,
    ) -> Dict[str, List[Dict]]:
        """
        Fetch transfer history.  Returns raw wallet-rpc transfer objects.

        Each transfer has:
            type, txid, amount (piconero), confirmations, subaddr_index, height, ...
        """
        params: Dict = {
            "in": incoming,
            "out": outgoing,
            "pending": True,
            "failed": False,
            "pool": True,  # include mempool
            "account_index": account_index,
        }
        if subaddr_indices:
            params["subaddr_indices"] = subaddr_indices
        if min_height is not None:
            params["min_height"] = min_height
            params["filter_by_height"] = True

        return self._call("get_transfers", params)

    def get_transfer_by_txid(self, txid: str, account_index: int = 0) -> Optional[Dict]:
        """Fetch a single transfer by its transaction ID."""
        try:
            result = self._call("get_transfer_by_txid", {"txid": txid, "account_index": account_index})
            return result.get("transfer")
        except RuntimeError:
            return None

    def check_incoming_to_subaddress(
        self,
        address_index: int,
        expected_amount_xmr: Decimal,
        required_confirmations: int = 10,
        account_index: int = 0,
    ) -> Tuple[bool, Optional[str], int]:
        """
        Poll whether an expected payment has arrived at a coordinator subaddress.

        Returns
        -------
        (received, txid, confirmations)
            received        - True if amount confirmed at/above threshold
            txid            - transaction id if found, else None
            confirmations   - number of confirmations (0 if not found)
        """
        result = self.get_transfers(
            incoming=True,
            account_index=account_index,
            subaddr_indices=[address_index],
        )
        incoming = result.get("in", []) + result.get("pool", [])

        for tx in incoming:
            received_pico = tx.get("amount", 0)
            received_xmr = pico_to_xmr(received_pico)
            confs = tx.get("confirmations", 0)

            # Accept if received amount is ≥ expected (allow minor rounding)
            if received_xmr >= expected_amount_xmr * Decimal("0.999"):
                locked = received_xmr >= expected_amount_xmr and confs >= required_confirmations
                return locked, tx.get("txid"), confs

        return False, None, 0

    # ── Sending XMR ───────────────────────────────────────────────────────────

    def transfer(
        self,
        destinations: List[Dict],  # [{"address": ..., "amount": piconero_int}]
        account_index: int = 0,
        priority: int = 1,  # 0=default, 1=unimportant, 2=normal, 3=elevated, 4=priority
        get_tx_key: bool = True,
    ) -> Dict[str, Any]:
        """
        Send XMR to one or more destinations.

        Returns dict with:
            tx_hash     - transaction hash
            tx_key      - sender's proof key (for dispute resolution)
            amount      - piconero sent
            fee         - piconero fee
        """
        result = self._call(
            "transfer",
            {
                "destinations": destinations,
                "account_index": account_index,
                "priority": priority,
                "get_tx_key": get_tx_key,
                "do_not_relay": False,
            },
        )
        return {
            "tx_hash": result["tx_hash"],
            "tx_key": result.get("tx_key", ""),
            "amount": pico_to_xmr(result["amount"]),
            "fee": pico_to_xmr(result["fee"]),
        }

    def sweep_single(
        self,
        address: str,
        key_image: str,
        account_index: int = 0,
    ) -> Dict[str, Any]:
        """Sweep a single output (by key image) to an address."""
        result = self._call(
            "sweep_single",
            {
                "address": address,
                "account_index": account_index,
                "key_image": key_image,
                "do_not_relay": False,
            },
        )
        return {
            "tx_hash": result["tx_hash"],
            "tx_key": result.get("tx_key", ""),
            "fee": pico_to_xmr(result["fee"]),
        }

    def send_to_address(
        self,
        address: str,
        amount_xmr: Decimal,
        priority: int = 2,
    ) -> Dict[str, Any]:
        """
        Convenience: send a specific XMR amount to a single address.
        """
        return self.transfer(
            destinations=[{"address": address, "amount": xmr_to_pico(amount_xmr)}],
            priority=priority,
        )

    # ── Transaction proof ─────────────────────────────────────────────────────

    def check_tx_proof(
        self,
        txid: str,
        address: str,
        signature: str,
        message: str = "",
    ) -> Dict[str, Any]:
        """Verify an outbound tx proof (SpendProof / OutProof)."""
        result = self._call(
            "check_tx_proof",
            {"txid": txid, "address": address, "signature": signature, "message": message},
        )
        return {
            "good": result.get("good", False),
            "received": pico_to_xmr(result.get("received", 0)),
            "in_pool": result.get("in_pool", False),
            "confirmations": result.get("confirmations", 0),
        }

    def get_tx_proof(self, txid: str, address: str, message: str = "") -> str:
        """Get an OutProof signature that the receiver can independently verify."""
        result = self._call(
            "get_tx_proof",
            {"txid": txid, "address": address, "message": message},
        )
        return result.get("signature", "")

    # ── Utility ───────────────────────────────────────────────────────────────

    def validate_address(self, address: str) -> bool:
        """Return True if the address is a valid Monero address (mainnet or stagenet)."""
        try:
            result = self._call("validate_address", {"address": address, "any_net_type": True})
            return result.get("valid", False)
        except RuntimeError:
            return False

    def get_version(self) -> str:
        result = self._call("get_version")
        return f"{result.get('version', 0)}"
