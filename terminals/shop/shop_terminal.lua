-- Guild shop. Monitor on top, storage behind the computer, output barrel in front, note block below.
-- The storage can be any inventory: a barrel, chest or Create item vault.
local TERMINAL_ID = -1                         -- set per shop
local TOKEN       = "your-token-here"          -- set per shop
local HOST        = "mc-banking-production.up.railway.app"
local WS_URL      = ("wss://%s/ws/terminal/%d?token=%s"):format(HOST, TERMINAL_ID, TOKEN)
local RECONNECT_DELAY = 30   -- seconds between reconnect attempts
local STOCK_INTERVAL  = 5    -- seconds between stock counts
local PAGE_TIME       = 5    -- seconds each page of listings is shown
local CLAIM_TIME      = 120  -- the server drops claims after this long
local OUTBOX_FILE     = "shop_outbox.json"

-- ── Peripherals ───────────────────────────────────────────────────────────────
-- By side rather than by block type, because the storage and the output can both be barrels
local OUTPUT_SIDE = "front"
local storage = peripheral.wrap("back")
local output  = peripheral.wrap(OUTPUT_SIDE)
local monitor = peripheral.find("monitor")

if not storage or not storage.list then
    error("No storage found. Put a barrel, chest or vault behind the computer")
end

if not output or not output.list then
    error("No output barrel found. Put one in front of the computer")
end

local shop_name     = "GUILD SHOP"
local listings      = {}
local claimed_name  = nil
local claimed_until = 0

-- ── Outbox ────────────────────────────────────────────────────────────────────
-- Reports of items this shop has dispensed. Each is written to disk as the items move and kept
-- until the server acknowledges it, so a lost connection loses nothing and a crash loses at most
-- the one stack that was moving.
local outbox = {}

local function save_outbox()
    local tmp  = OUTBOX_FILE .. ".tmp"
    local file = fs.open(tmp, "w")
    file.write(textutils.serialiseJSON(outbox))
    file.close()
    if fs.exists(OUTBOX_FILE) then fs.delete(OUTBOX_FILE) end
    fs.move(tmp, OUTBOX_FILE)
end

local function load_outbox()
    -- Only the .tmp file exists if we stopped between the delete and the move
    local path = fs.exists(OUTBOX_FILE) and OUTBOX_FILE or (OUTBOX_FILE .. ".tmp")
    if not fs.exists(path) then return end
    local file = fs.open(path, "r")
    local data = textutils.unserialiseJSON(file.readAll())
    file.close()
    for _, entry in ipairs(data or {}) do
        entry.ready = true  -- if we stopped partway through, report what had moved
        table.insert(outbox, entry)
    end
end

local function new_report(purchase_id)
    local key   = "purchase:" .. purchase_id
    local entry = {
        key     = key,
        type    = "purchase_complete",
        payload = { key = key, purchase_id = purchase_id, dispensed = 0 },
        ready   = false,
    }
    table.insert(outbox, entry)
    save_outbox()
    return entry
end

local function remove_report(key)
    for i, entry in ipairs(outbox) do
        if entry.key == key then
            table.remove(outbox, i)
            save_outbox()
            return
        end
    end
end

-- ── Stock and dispensing ──────────────────────────────────────────────────────
-- nbt is only set on items that differ from the plain one, such as enchanted or damaged tools.
-- Those must never be sold as the plain item.
local function matches(stack, wanted)
    return stack.name == wanted.item_name and stack.nbt == wanted.nbt
end

-- Returns how many there are, and a slot that holds some
local function count_item(stacks, wanted)
    local total, sample = 0, nil
    for slot, stack in pairs(stacks) do
        if matches(stack, wanted) then
            total  = total + stack.count
            sample = slot
        end
    end
    return total, sample
end

-- How many fit in a slot: 64 for most items, but 16 for ender pearls and 1 for swords.
-- Remembered, because looking it up takes a game tick.
local stack_sizes = {}

local function get_stack_size(wanted, sample)
    local key = wanted.item_name .. "|" .. (wanted.nbt or "")
    if not stack_sizes[key] and sample then
        local detail = storage.getItemDetail(sample)
        if detail and detail.name == wanted.item_name then stack_sizes[key] = detail.maxCount end
    end
    return stack_sizes[key] or 64
end

local function count_stock()
    local stacks, stock = storage.list(), {}
    for _, listing in ipairs(listings) do
        local count, sample = count_item(stacks, listing)
        table.insert(stock, {
            listing_id = listing.id,
            count      = count,
            stack_size = get_stack_size(listing, sample),
        })
    end
    return stock
end

local function free_output_slots()
    local used = 0
    for _ in pairs(output.list()) do used = used + 1 end
    return output.size() - used
end

-- Adds to entry as items move. Returns why it stopped short, or nil if everything was dispensed.
local function dispense(wanted, entry)
    local stacks = storage.list()
    local stock, sample = count_item(stacks, wanted)
    if stock < wanted.quantity then return "out_of_stock" end

    if math.ceil(wanted.quantity / get_stack_size(wanted, sample)) > free_output_slots() then return "output_full" end

    local remaining = wanted.quantity
    for slot, stack in pairs(stacks) do
        if remaining <= 0 then break end
        if matches(stack, wanted) then
            local moved = storage.pushItems(OUTPUT_SIDE, slot, math.min(stack.count, remaining))
            if moved > 0 then
                remaining = remaining - moved
                entry.payload.dispensed = entry.payload.dispensed + moved
                save_outbox()
            end
        end
    end
    return remaining > 0 and "incomplete" or nil
end

-- ── Display ───────────────────────────────────────────────────────────────────
local page       = 0
local hold_until = 0  -- a status message stays up until then

local function write_monitor(text, color, x, y)
    if not monitor then return end
    local w = monitor.getSize()
    text = text:sub(1, w)
    if x == "center" then x = math.floor((w - #text) / 2) + 1 end
    monitor.setCursorPos(x, y)
    monitor.setTextColor(color)
    monitor.write(text)
end

local function clear_monitor()
    if not monitor then return end
    monitor.setBackgroundColor(colors.black)
    monitor.clear()
    write_monitor(shop_name, colors.yellow, "center", 1)
end

local function show_status(line1, line2, color, seconds)
    hold_until = os.clock() + seconds
    clear_monitor()
    write_monitor(line1, color, "center", 4)
    write_monitor(line2, colors.white, "center", 5)
end

-- "minecraft:oak_log" -> "Oak Log"
local function pretty_name(item_name)
    local name = item_name:gsub("^.*[:/]", ""):gsub("_", " ")
    return (name:gsub("(%a)(%w*)", function(first, rest) return first:upper() .. rest end))
end

local function draw_listings()
    if not monitor then return end
    clear_monitor()
    local _, h = monitor.getSize()

    if claimed_name and os.clock() < claimed_until then
        write_monitor("For " .. claimed_name, colors.cyan, "center", 2)
        write_monitor("/buy <number>", colors.lightBlue, "center", h)
    else
        write_monitor("Terminal ID: " .. TERMINAL_ID, colors.cyan, "center", 2)
        write_monitor("/claim_terminal", colors.lightBlue, "center", h)
    end

    if #listings == 0 then
        write_monitor("Nothing for sale", colors.white, "center", 4)
        return
    end

    -- Two lines each, between the header and the footer
    local per_page = math.max(1, math.floor((h - 4) / 2))
    local pages    = math.ceil(#listings / per_page)
    page = page % pages
    local stacks = storage.list()
    for row = 1, per_page do
        local listing = listings[page * per_page + row]
        if not listing then break end
        local y        = 2 + row * 2
        local in_stock = count_item(stacks, listing) >= listing.quantity
        write_monitor(("#%d %s"):format(listing.id, pretty_name(listing.item_name)), colors.white, 1, y)
        if in_stock then
            write_monitor(("  %d for $%s"):format(listing.quantity, listing.price), colors.lime, 1, y + 1)
        else
            write_monitor("  SOLD OUT", colors.red, 1, y + 1)
        end
    end
    page = page + 1
end

local function alert()
    -- Pulse redstone below for the note block
    redstone.setOutput("bottom", true)
    sleep(0.1)
    redstone.setOutput("bottom", false)
end

-- ── WebSocket message handler ─────────────────────────────────────────────────
local ws = nil
local stock_sent = nil  -- the last stock report, so only changes are sent

local function send(data)
    if ws then
        ws.send(textutils.serialiseJSON(data))
    end
end

local function send_report(entry)
    send({ type = entry.type, payload = entry.payload })
end

local function flush_outbox()
    for _, entry in ipairs(outbox) do
        if entry.ready then send_report(entry) end
    end
end

local function report_stock()
    -- Includes the room in the output, so the server can refuse a sale before charging for it
    local report = { items = count_stock(), free_slots = free_output_slots() }
    local text   = textutils.serialiseJSON(report)
    if text ~= stock_sent then
        send({ type = "stock", payload = report })
        stock_sent = text
    end
end

local function handle_message(msg)
    local t = msg.type
    local p = msg.payload or {}

    if t == "pong" then
        -- keepalive acknowledged, nothing to do

    elseif t == "listings" then
        shop_name = p.name or shop_name
        listings  = p.listings or {}
        page      = 0
        report_stock()
        if os.clock() >= hold_until then draw_listings() end

    elseif t == "claim_active" then
        claimed_name  = p.display_name or "Unknown"
        claimed_until = os.clock() + CLAIM_TIME
        hold_until    = 0
        alert()
        draw_listings()

    elseif t == "claim_released" then
        claimed_name = nil
        draw_listings()

    elseif t == "dispense" then
        claimed_name = nil
        alert()
        show_status("Dispensing...", "Please wait.", colors.yellow, 60)

        local entry  = new_report(p.purchase_id)
        local ok, reason = pcall(dispense, p, entry)
        if not ok then
            print("Error while dispensing: " .. tostring(reason))
            reason = "incomplete"
        end
        entry.payload.reason = reason
        entry.ready = true
        save_outbox()
        pcall(send_report, entry)  -- flush_outbox retries if this fails

        if not reason then
            show_status("Thank you!", "Take your items.", colors.lime, 10)
        elseif reason == "output_full" then
            show_status("Barrel full!", "You're refunded.", colors.red, 10)
        elseif reason == "out_of_stock" then
            show_status("Out of stock!", "You're refunded.", colors.red, 10)
        else
            show_status("Partial fill!", "Rest is refunded.", colors.orange, 10)
        end

    elseif t == "ack" then
        remove_report(p.key)

    elseif t == "disconnect" then
        print("Server requested disconnect: " .. (msg.reason or p.reason or "unknown"))
        if ws then ws.close() end

    else
        print("Unknown message type: " .. tostring(t))
    end
end

-- ── Loops ─────────────────────────────────────────────────────────────────────
-- Messages are queued and handled in their own loop. That way none are missed while one is
-- being handled, and losing the connection can't stop a purchase halfway.
local inbox = {}

local function worker_loop()
    while true do
        while #inbox == 0 do os.pullEvent("shop_message") end
        local ok, err = pcall(handle_message, table.remove(inbox, 1))
        if not ok then
            if err == "Terminated" then error(err, 0) end
            print("Error handling message: " .. tostring(err))
        end
    end
end

local function receive_loop()
    while true do
        local raw = ws.receive()
        if not raw then
            print("Connection closed by server")
            return
        end
        local ok, msg = pcall(textutils.unserialiseJSON, raw)
        if ok and type(msg) == "table" then
            table.insert(inbox, msg)
            os.queueEvent("shop_message")
        else
            print("Bad message: " .. tostring(raw))
        end
    end
end

-- Asks for the listings once receive_loop is running, so the answer can't be missed.
-- Also repeats reports the server hasn't acknowledged.
local function keepalive_loop()
    send({ type = "shop_ready" })
    while true do
        sleep(30)
        send({ type = "ping" })
        flush_outbox()
    end
end

local function stock_loop()
    while true do
        sleep(STOCK_INTERVAL)
        report_stock()
    end
end

local function display_loop()
    while true do
        sleep(PAGE_TIME)
        if os.clock() >= hold_until then draw_listings() end
    end
end

local function connection_loop()
    while true do
        clear_monitor()
        write_monitor("Connecting...", colors.orange, "center", 4)
        print("Connecting to " .. HOST)
        local ok, err = pcall(function()
            ws = http.websocket(WS_URL)
            if not ws then
                error("WebSocket connection failed")
            end

            print("Connected!")
            flush_outbox()
            parallel.waitForAny(receive_loop, keepalive_loop, stock_loop, display_loop)
        end)

        if not ok then
            if err == "Terminated" then error(err, 0) end
            print("Connection error: " .. tostring(err))
        end

        -- Clean up
        if ws then pcall(ws.close) end
        ws           = nil
        stock_sent   = nil  -- the server forgets the stock when the connection closes
        claimed_name = nil
        clear_monitor()
        write_monitor("Offline", colors.red, "center", 4)
        print("Reconnecting in " .. RECONNECT_DELAY .. " seconds...")
        sleep(RECONNECT_DELAY)
    end
end

load_outbox()
parallel.waitForAny(connection_loop, worker_loop)
