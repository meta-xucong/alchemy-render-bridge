"""404token's fixed-purpose connection to the Veyra account wallet."""
import re

import httpx


WALLET_ORIGIN = "https://aiself.vip"
WALLET_ROUTE = "/api/veyra/internal/provider-404token/rewards/"


class RewardWalletUnavailable(Exception):
    pass


def reward_amount(images):
    cents = images * 2
    return f"{cents // 100}.{cents % 100:02d}"


class ProviderRewardWallet:
    def __init__(self, token, *, transport=None):
        if not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9_-]{32,256}", token):
            raise ValueError("A separate wallet reward token is required")
        self.http = httpx.AsyncClient(base_url=WALLET_ORIGIN,
                                      timeout=httpx.Timeout(10, connect=3), trust_env=False,
                                      follow_redirects=False, transport=transport,
                                      headers={"X-Veyra-404token-Reward-Token": token})

    async def _request(self, owner, *, before=None, receipts=None):
        try:
            address = WALLET_ROUTE + str(owner)
            if receipts is None:
                response = await self.http.get(address, params={"before": before} if before is not None else None)
            else:
                response = await self.http.post(address, json={"receipt_ids": receipts})
            response.raise_for_status()
            body = response.json()
            if type(body.get("code")) is not int or body["code"] != 0 or not isinstance(body.get("data"), dict):
                raise ValueError("Invalid wallet response")
            return body["data"]
        except (httpx.HTTPError, AttributeError, KeyError, TypeError, ValueError):
            raise RewardWalletUnavailable from None

    async def history(self, owner, before=None):
        value = await self._request(owner, before=before)
        images, page, cursor = value.get("images"), value.get("history"), value.get("next_before")
        if (type(images) is not int or not 0 <= images <= 2**53 - 1 or value.get("amount") != reward_amount(images)
                or not isinstance(page, list) or len(page) > 20
                or (cursor is not None and (type(cursor) is not int or not 0 < cursor <= 2**53 - 1))):
            raise RewardWalletUnavailable
        history = []
        for row in page:
            if not isinstance(row, dict):
                raise RewardWalletUnavailable
            count, stamp = row.get("images"), row.get("credited_at")
            if (type(count) is not int or not 0 < count <= 100 or row.get("amount") != reward_amount(count)
                    or not isinstance(stamp, str) or len(stamp) > 40):
                raise RewardWalletUnavailable
            history.append({"images": count, "amount": row["amount"], "credited_at": stamp})
        return {"images": images, "amount": value["amount"], "history": history, "next_before": cursor}

    async def credit(self, owner, receipts):
        value = await self._request(owner, receipts=receipts)
        added = value.get("added_images")
        if type(added) is not int or not 0 <= added <= len(receipts) or value.get("amount") != reward_amount(added):
            raise RewardWalletUnavailable
        return {"added_images": added, "amount": value["amount"]}

    async def close(self):
        await self.http.aclose()
