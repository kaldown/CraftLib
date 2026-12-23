-- scripts/tests/test_cooldowns.lua
-- The shipped Data/<Bucket>/Cooldowns.lua files through RegisterCooldowns, GetRecipeCooldown
-- and GetCooldownItem, per client. All five files are loaded each time, as the TOC does: only
-- the running client's may register.
-- Run from the CraftLib repo root: lua5.1 scripts/tests/test_cooldowns.lua
local report = print
local passed, failed = 0, 0
local function check(name, got, want)
    if got == want then passed = passed + 1; report("ok   - " .. name)
    else
        failed = failed + 1
        report("FAIL - " .. name .. ": got " .. tostring(got) .. ", want " .. tostring(want))
    end
end

local BUCKETS = { "TBC", "SoD", "Vanilla", "WotLK", "Forever" }

local function loadCraftLib(iface, activeSeason, noData)
    _G.GetBuildInfo = function() return "x", "00000", "date", iface end
    _G.CreateFrame = function()
        return { RegisterEvent = function() end, UnregisterEvent = function() end, SetScript = function() end }
    end
    _G.print = function() end
    _G.C_Seasons = activeSeason and { GetActiveSeason = function() return activeSeason end } or nil
    _G.Enum = activeSeason and { SeasonID = { SeasonOfDiscovery = 2 } } or nil
    local CraftLib = {}
    assert(loadfile("Core/Constants.lua"))("CraftLib", CraftLib)
    assert(loadfile("Core/Init.lua"))("CraftLib", CraftLib)
    if not noData then
        for _, bucket in ipairs(BUCKETS) do
            assert(loadfile("Data/" .. bucket .. "/Cooldowns.lua"))("CraftLib", CraftLib)
        end
    end
    return CraftLib
end

local function seconds(lib, itemId)
    local item = lib:GetCooldownItem(itemId)
    return item and item.seconds
end

local forever = loadCraftLib(16001)
check("Forever: Mooncloth", forever:GetRecipeCooldown(18560), 342000)
check("Forever: Transmute Iron to Gold", forever:GetRecipeCooldown(11479), 3600)
check("Forever: Transmute Arcanite", forever:GetRecipeCooldown(17187), 169200)
check("Forever: Transmute Elemental Fire is short", forever:GetRecipeCooldown(25146), nil)
check("Forever: item Mooncloth", seconds(forever, 14342), 342000)
check("Forever: item Mooncloth has no via", forever:GetCooldownItem(14342).via, nil)
check("Forever: item Arcanite Bar", seconds(forever, 12360), 169200)
check("Forever: item Legionite Bar", seconds(forever, 251290), 169200)
check("Forever: item Refined Deeprock Salt", seconds(forever, 15409), 255600)
check("Forever: item Cured Rugged Hide", seconds(forever, 15407), 255600)
check("Forever: Cured Rugged Hide via the salt", forever:GetCooldownItem(15407).via, 15409)
check("Forever: item Delicate Arcanite Converter", seconds(forever, 16006), 169200)
check("Forever: the converter via Arcanite Bar", forever:GetCooldownItem(16006).via, 12360)
check("Forever: item Arcanite Rod takes three bars", seconds(forever, 16206), 507600)
check("Forever: item Dimensional Transporter takes two Legionite Bars", seconds(forever, 260823), 338400)
check("Forever: Essence of Fire is not listed", forever:GetCooldownItem(7078), nil)
check("Forever: Essence of Earth is not listed", forever:GetCooldownItem(7076), nil)
check("Forever: Gold Bar is not listed", forever:GetCooldownItem(3577), nil)

for name, lib in pairs({ Vanilla = loadCraftLib(11508), SoD = loadCraftLib(11508, 2) }) do
    check(name .. ": Mooncloth", lib:GetRecipeCooldown(18560), 345600)
    check(name .. ": Transmute Iron to Gold", lib:GetRecipeCooldown(11479), 86400)
    check(name .. ": item Refined Deeprock Salt", seconds(lib, 15409), 259200)
    check(name .. ": item Arcanite Bar", seconds(lib, 12360), 172800)
    check(name .. ": item Delicate Arcanite Converter", seconds(lib, 16006), 172800)
    check(name .. ": Cured Rugged Hide via the salt", lib:GetCooldownItem(15407).via, 15409)
    check(name .. ": Forever's Legionite Bar is absent", lib:GetCooldownItem(251290), nil)
end

local wotlk = loadCraftLib(30403)
for _, itemId in ipairs({ 14342, 12360, 15409, 15407, 16006, 16206, 21845, 24271, 24272, 23571, 25867, 25868 }) do
    check("WotLK: item " .. itemId .. " has no cooldown", wotlk:GetCooldownItem(itemId), nil)
end
check("WotLK: Transmute Iron to Gold", wotlk:GetRecipeCooldown(11479), 72000)

local tbc = loadCraftLib(20505)
check("TBC: item Cured Rugged Hide", seconds(tbc, 15407), 255600)
check("TBC: Cured Rugged Hide via the salt", tbc:GetCooldownItem(15407).via, 15409)
for name, want in pairs({ ["21845 Primal Mooncloth"] = 331200, ["24271 Spellcloth"] = 331200, ["24272 Shadowcloth"] = 331200,
                          ["23571 Primal Might"] = 72000, ["25867 Earthstorm Diamond"] = 72000, ["25868 Skyfire Diamond"] = 72000 }) do
    check("TBC: item " .. name, seconds(tbc, tonumber(name:match("%d+"))), want)
end
check("TBC: Arcanite has none, so the converter is absent", tbc:GetCooldownItem(16006), nil)
check("TBC: Mooncloth has no cooldown", tbc:GetRecipeCooldown(18560), nil)

local guard = loadCraftLib(16001, nil, true)
guard:RegisterCooldowns({ profile = "TBC", recipes = { [1] = 3600 }, items = { [2] = { seconds = 3600 } } })
guard:RegisterCooldowns({ recipes = { [1] = 3600 }, items = { [2] = { seconds = 3600 } } })
check("another profile's recipes do not register", guard:GetRecipeCooldown(1), nil)
check("another profile's items do not register", guard:GetCooldownItem(2), nil)

local unknown = loadCraftLib(40400)
unknown:RegisterCooldowns({ recipes = { [1] = 3600 } })
check("unsupported client: nothing registers", next(unknown.recipeCooldowns), nil)

report(string.format("\n%d passed, %d failed", passed, failed))
os.exit(failed == 0 and 0 or 1)
