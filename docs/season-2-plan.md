# Season 2: iron-based pricing, purchase orders, guild shops

Each phase is its own commit with tests, and can start in a fresh session. First step: copy this plan to `docs/season-2-plan.md` so new sessions can pick it up.

## Phase 1: Schema and money bugs (done)
- **Fresh database.** The app only runs `create_all`, which never alters existing tables. The new server starts with an empty Neon database, with no migration tool.
- **Accounts:** replace `owner_id` with separate `player_id` and `guild_id`, exactly one set. This fixes both guild/player ID bugs, which shop payouts would otherwise hit.
- **Withdrawals:** store the amount paid and send the withdrawal ID to the terminal. Refunds become exact, confirmations match the right withdrawal, and partial dispenses refund what's missing.
- **Deposits:** today a player can take items out of the barrel before pressing Confirm and still get paid. Change it so the terminal moves the items first, then the bank credits what actually arrived.

## Phase 2: Iron pricing (done, prices replaced in Phase 6)
- **Iron is fixed at $1 per ingot**, as copper was at $0.01 per nugget. Remove the copper special cases, the inflation multiplier and `zz_sync_copper_supply`.
- **Units:** prices are stored per ingot, because a $1/9 nugget doesn't fit in cents. Vault counts stay in nuggets; players see and type ingots. Deposits round down and withdrawals round up.
- **Base price and target supply, in ingots:** copper $0.20 / 16,000; zinc $0.30 / 8,000; gold $5 / 2,000; diamond $20 / 400. Iron gets a 16,000 reserve goal for display only.
- **Why these targets:** each is 8x my guess at a medium haul (2,000 copper, 1,000 zinc, 250 gold, 50 diamonds). One haul then lowers the price about 4% at target, or 7–8% at half target.
- **Less launch rush:** cap prices at 2x base (was 5x) and lower elasticity from 0.5 to 0.35. The first 200 gold into an empty vault pays $2,000; last season's curve would pay about $4,300 at these bases and targets.
- Fix the bug that prices items at $0 when the vault is nearly empty, and make seeding update existing rows.

## Phase 3: Purchase orders (done)
- `/order material quantity max_total`, `/orders` and `/cancel_order`. No money is held.
- One order per player. They can't place another until it's cancelled or fully collected.
- An open order blocks only withdrawals from the bank vault. Player transfers, guild deposits, guild treasury withdrawals and shop purchases are all still allowed.
- After every deposit or refund, check that material's orders oldest first. Fill each one that has enough stock and costs no more than its maximum, otherwise try the next. No partial fills.
- If the player can't afford a fill, it's skipped, they get one DM, and they keep their place in line.
- A fill charges the actual cost, reserves the items and DMs the player, who runs `/collect` at a bank terminal. Anything not dispensed stays reserved for them.
- Iron's price never moves, so iron orders under $1 per ingot are rejected and the rest simply wait for stock.

## Phase 4: Guild shops (done)
- Officers and captains use `/shop_create` (name, location; token sent by DM), `/shop_add` (item ID, quantity, price) and `/shop_remove`. This reuses the existing shop terminal and listing tables.
- New `terminals/shop/shop_terminal.lua`, modelled on `bank_terminal.lua`: same structure (outbox, worker loop, reconnecting) and a similar physical layout, so guilds can build a shop the way the bank is built.
- **Layout:** monitor on top, storage behind the computer, output barrel in front, note block below (pulsed with redstone on claims and sales). The storage is generic: whatever inventory is at the back (barrel, chest or Create item vault). Use `peripheral.wrap("back")` and `peripheral.wrap("front")`, not `peripheral.find` by block type as the bank does, because the storage and the output can both be barrels.
- It reports stock, shows listings on the monitor and dispenses into the output barrel.
- Buyers claim the shop and use `/buy`. The money is held, then goes to the guild treasury once the shop confirms dispensing, or is refunded if it fails. `/find_item` lists price, stock and location.
- Undispensed items are refunded in proportion. If a shop never reports back, `zz_refund_stale_purchases` refunds the buyer.
- Shops only sell plain items. The database and terminal can match an item's NBT, but `/shop_add` has no way to pick it, so enchanted or damaged items count as out of stock.
- A guild can't disband during an unfinished purchase. Disbanding deletes its shops.
- Buying from a shop must stay allowed with open purchase orders. Call `fill_orders()` after anything outside a slash command that changes supply or balances.
- Guilds control their own computers, so a shop could lie about dispensing. The server sets prices and logs every sale, so a dishonest shop can cheat a buyer but can't create money. Bank messages, such as deposits, are ignored from shop terminals.

## Phase 6: Diamond pricing and guild salaries (done)
- **Diamonds are fixed at $40.** Iron, copper and gold can be farmed, and a farm earned money forever at a fixed or slowly falling price.
- **Base price and target supply, in ingots:** iron $0.25 / 16,000; copper $0.20 / 16,000; zinc $0.50 / 8,000; gold $2 / 2,000. Diamonds have a 400 reserve goal for display only.
- **Prices reach $0 when a material fills its share of a full 3x3x9 vault** (1,620 slots of 576 ingots as blocks): 20% each for iron, copper and zinc, 5% for gold, and the rest for diamonds. Up to the target, prices follow the Phase 2 curve. Above it they fall with the square of the room left.
- **The most each can ever pay out**, unless withdrawals make room: iron about $19,800, copper $15,800, zinc and gold $35,300 each.
- The dollar can't run out, but diamonds can: their price doesn't rise as the vault empties, so orders may wait for stock.
- **Deposits at a terminal go to the player's guild** if they're in one when the items are collected. The confirmation says so first. Refunds still go to whoever paid.
- **Every member gets the same salary each hour**, $5 unless the captain changes it with `/guild_salary` ($0 turns it off). If the treasury can't cover everyone, nobody is paid, and members are told once until a payday succeeds. Hours missed while the bot is down aren't paid back.
- Payroll has its own `guild_payroll` table, because `create_all` can add tables to the live database but not columns.

## Phase 7: Checking the output barrel before charging (done)
- **Terminals report how many slots are free in the output barrel**, and shops also report how many of each item fit in a slot. `/withdraw`, `/collect` and `/buy` refuse before any money moves if it won't fit.
- **The terminal still has the final say**, since the barrel can change after its last report. If it refuses, the player is refunded, or their order stays ready to collect.
- **The bank plans with the forms really in the vault.** If the vault manager hasn't packed loose ingots into blocks yet, it dispenses nothing instead of part of it.
- Programs from before this phase still work. They don't report free slots, so only the terminal's own check applies.

## Storage (Neon's 1 GB limit)
- **Expected use:** about 10 MB for the season, assuming 50 players making 50 transactions a day for 14 days at roughly 300 bytes each. Paying for storage shouldn't be necessary.
- **Keep shop stock in memory**, not in the database. Shops report it often, so saving every update would be the main source of bloat. After a bot restart, shops resend it when they reconnect.
- **Clean up daily (done):** delete finished withdrawals and closed orders after 7 days. Pending withdrawals, open orders and uncollected items are never deleted.
- **Keep all transactions for the season**, since they're the money record. Export them locally when it ends, then clear the database.
- `zz_bank_supply` shows the database size, so growth is visible early.

## Phase 5: Railway move and live testing (after all features are in)
- AWS scripts and the systemd service are already removed from the repo.
- The `Dockerfile` start command uses Railway's `PORT` (done). Run a single replica, since terminal connections and shop stock are kept in memory.
- Both terminal programs point at the Railway address over `wss://` (done).
- You add `DATABASE_URL`, `DISCORD_TOKEN`, `GUILD_ID` and `MY_ID` directly in Railway.
- Then test everything in-game together: deposits, withdrawals, orders and shops.

## Testing
- Keep the black box suite passing. Only tests that assume the copper peg get rewritten, and each fixed bug loses its `known_bug` mark.
- `tests/test_bank_terminal_lua.py` and `tests/test_shop_terminal_lua.py` run the terminals against stand-ins for the ComputerCraft APIs. Real peripherals stay unproven until the in-game testing in phase 5. Leave time before launch to fix what that finds.

## Decisions
- Diamonds, not iron, are the unit of account (see Phase 6), since iron can be farmed.
- Last season's database is already gone, so there's no deposit history. The haul sizes behind the supply targets are guesses; adjust `MATERIALS` in `app/services/materials.py` if real hauls differ.
- All bank terminals share one vault.
