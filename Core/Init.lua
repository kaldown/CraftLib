-- Core/Init.lua
-- CraftLib public API
local ADDON_NAME, CraftLib = ...

-- Internal storage
CraftLib.professions = {}
CraftLib.items = {}
CraftLib.productIndex = {}  -- Reverse lookup: itemId -> recipes that produce it

-- Build-time-generated per-unit vendor BUY prices (copper): itemId -> perUnit, populated
-- ONLY for confirmed vendor-stocked reagents (see Data/<Flavor>/VendorPrices.lua). Kept as
-- a separate keyed table rather than a field on each reagent to avoid duplicating one
-- reagent's price across the hundreds of recipes that use it.
CraftLib.vendorBuyPrices = {}

-- Long cooldowns (one hour or more, in seconds) of the running client, generated from its
-- game data (see Data/<Bucket>/Cooldowns.lua): recipe spell id -> seconds, and the
-- materials only such a spell makes: itemId -> { seconds, via }.
CraftLib.recipeCooldowns = {}
CraftLib.cooldownItems = {}

--------------------------------------------------------------------------------
-- Profile detection (client lineage + expansion tier)
--------------------------------------------------------------------------------

-- WHY ranges per client minor version (not "major digit" arithmetic): the major digit
-- no longer identifies a game (1.60 WoW Forever shares major 1 with Classic Era), and an
-- unknown client must get NO data rather than a guessed bucket. Ranges, not exact
-- numbers, so a patch bump inside a supported line (2.5.5 -> 2.5.6) keeps working.
local INTERFACE_PROFILES = {
    { min = 11500, max = 11599, profile = "VANILLA" }, -- Classic Era / Anniversary 1.15.x
    -- WoW Forever 1.60 (16001): its own ruleset and bucket. DetectProfile matches this
    -- range itself, before the SoD test (see there); the row keeps the table a complete
    -- list of the supported clients.
    { min = 16000, max = 19999, profile = "FOREVER" },
    { min = 20500, max = 20599, profile = "TBC" },     -- TBC Anniversary 2.5.x
    { min = 30300, max = 30499, profile = "WOTLK" },   -- WotLK 3.3.5a (30300) and WotLK Classic 3.4.x
    { min = 38000, max = 38099, profile = "WOTLK" },   -- Titan 3.80.x: seasonal WotLK, uses the WotLK bucket
}

-- Interface number of the running client, or nil when GetBuildInfo is missing/odd.
local function GetInterfaceNumber()
    if not GetBuildInfo then return nil end
    local iface = select(4, GetBuildInfo())
    if type(iface) ~= "number" then return nil end
    return iface
end

-- Detect the running client's PROFILE (lineage + expansion tier), or nil when the
-- client is not supported. WoW Forever is checked first (its project id, then interface
-- 16000-19999), then SoD (a parallel ruleset on the 1.15 client); otherwise the interface
-- number is matched against INTERFACE_PROFILES. C_Seasons/Enum are nil on TBC/WotLK
-- (guarded).
function CraftLib:DetectProfile()
    -- WHY Forever is checked BEFORE the SoD test: its interface (16001) has major digit 1
    -- like Era, but it is a separate ruleset with its own bucket, and C_Seasons does not
    -- exist there, so SoD detection must never get a chance to claim or mis-route it.
    -- The project-id test is explicit (both globals non-nil and equal) because
    -- WOW_PROJECT_CLASSIC also exists on Forever and is NOT a Forever marker.
    if WOW_PROJECT_ID ~= nil and WOW_PROJECT_CAMELOT ~= nil
        and WOW_PROJECT_ID == WOW_PROJECT_CAMELOT then
        return self.Constants.PROFILE.FOREVER
    end
    -- WHY this early range check duplicates the INTERFACE_PROFILES row: the table is read
    -- only after the SoD test, which must never see a Forever client.
    local forever = GetInterfaceNumber()
    if forever and forever >= 16000 and forever <= 19999 then
        return self.Constants.PROFILE.FOREVER
    end
    if C_Seasons and C_Seasons.GetActiveSeason then
        local sod = (Enum and Enum.SeasonID and Enum.SeasonID.SeasonOfDiscovery) or 2
        if C_Seasons.GetActiveSeason() == sod then
            return self.Constants.PROFILE.SOD
        end
    end
    local iface = GetInterfaceNumber()
    if not iface then return nil end
    for _, range in ipairs(INTERFACE_PROFILES) do
        if iface >= range.min and iface <= range.max then
            return self.Constants.PROFILE[range.profile]
        end
    end
    return nil
end

-- Computed once at load time (Init.lua runs before any Data/* file via TOC order).
CraftLib.activeProfile = CraftLib:DetectProfile()

-- Back-compat: GetActiveFlavor keeps its original DEFAULT/SOD contract (the continuous
-- tiers collapse to DEFAULT). New, tier-aware callers use GetActiveProfile.
-- nil on an unsupported client (activeProfile nil), so callers never read a guessed flavor.
if CraftLib.activeProfile == nil then
    CraftLib.activeFlavor = nil
elseif CraftLib.activeProfile == CraftLib.Constants.PROFILE.SOD then
    CraftLib.activeFlavor = CraftLib.Constants.FLAVOR.SOD
else
    CraftLib.activeFlavor = CraftLib.Constants.FLAVOR.DEFAULT
end

--- Get the active client profile ("VANILLA" | "TBC" | "WOTLK" | "SOD" | "FOREVER"), or nil on an
--- unsupported client.
function CraftLib:GetActiveProfile()
    return self.activeProfile
end

--- Back-compat alias: returns "DEFAULT" or "SOD", or nil on an unsupported client.
function CraftLib:GetActiveFlavor()
    return self.activeFlavor
end

--- Back-compat alias for the old flavor detector.
function CraftLib:DetectFlavor()
    local profile = self:DetectProfile()
    if profile == nil then return nil end
    return (profile == self.Constants.PROFILE.SOD)
        and self.Constants.FLAVOR.SOD or self.Constants.FLAVOR.DEFAULT
end

--------------------------------------------------------------------------------
-- Profession Registration API
--------------------------------------------------------------------------------

--- Register a profession's recipe data
-- @param professionKey string Unique key (e.g., "firstAid", "cooking")
-- @param data table Profession data table
function CraftLib:RegisterProfession(professionKey, data)
    -- Unsupported client: register nothing. An explicit short-circuit, redundant with the
    -- profile guard below (no dataset's profile can match a nil activeProfile), kept so
    -- the intent is visible.
    if self.activeProfile == nil then return end
    -- Skip datasets whose declared client PROFILE does not match the running client.
    -- Regenerated files carry profile=; the shim resolves any stray pre-migration file
    -- (legacy flavor="SOD", or untagged => the historical DEFAULT/TBC bucket).
    local p = data.profile
        or (data.flavor == self.Constants.FLAVOR.SOD and self.Constants.PROFILE.SOD)
        or self.Constants.PROFILE.TBC
    if p ~= self.activeProfile then
        return
    end

    if self.professions[professionKey] then
        -- Merge data if already exists (allows multi-file registration)
        local existing = self.professions[professionKey]
        for _, recipe in ipairs(data.recipes or {}) do
            table.insert(existing.recipes, recipe)
        end
    else
        self.professions[professionKey] = {
            id = data.id,
            name = data.name,
            expansion = data.expansion,
            milestones = data.milestones or {},
            recipes = data.recipes or {},
            -- The specializations the recipes need ({ spellId, name } each); nil when none
            -- does, or the data predates the field.
            specializations = data.specializations,
        }
    end

    -- Index items for fast lookup
    for _, recipe in ipairs(data.recipes or {}) do
        if recipe.itemId then
            self.items[recipe.itemId] = recipe

            -- Build reverse lookup (itemId -> recipes that produce it)
            self.productIndex[recipe.itemId] = self.productIndex[recipe.itemId] or {}
            table.insert(self.productIndex[recipe.itemId], {
                recipe = recipe,
                professionKey = professionKey,
                yield = recipe.yield or 1,
            })
        end
    end
end

--- Register a curated table of per-unit vendor BUY prices (copper).
-- @param data table { flavor = "SOD"|nil, prices = { [itemId] = perUnitCopper, ... } }
function CraftLib:RegisterVendorPrices(data)
    if self.activeProfile == nil then return end  -- unsupported client: no data
    -- WHY mirror RegisterProfession's flavor guard EXACTLY: only the active flavor's bucket
    -- may register, preserving the SoD/non-SoD non-mixing invariant the whole data
    -- architecture depends on. A SoD-only price must never leak onto a TBC client.
    local p = data.profile
        or (data.flavor == self.Constants.FLAVOR.SOD and self.Constants.PROFILE.SOD)
        or self.Constants.PROFILE.TBC
    if p ~= self.activeProfile then
        return
    end
    for itemId, perUnit in pairs(data.prices or {}) do
        self.vendorBuyPrices[itemId] = perUnit
    end
end

--- Register the long cooldowns of one client.
-- @param data table { profile = "FOREVER", recipes = { [spellId] = seconds },
--   items = { [itemId] = { seconds = n, via = itemId or nil } } }
function CraftLib:RegisterCooldowns(data)
    if self.activeProfile == nil then return end  -- unsupported client: no data
    -- The clients differ (Mooncloth: 95 h on Forever, 96 h on Era, none on TBC), so only
    -- the running client's table may register. No untagged = TBC fallback as in
    -- RegisterProfession: no cooldown file was ever written without a profile.
    if data.profile ~= self.activeProfile then return end
    for spellId, seconds in pairs(data.recipes or {}) do
        self.recipeCooldowns[spellId] = seconds
    end
    for itemId, info in pairs(data.items or {}) do
        self.cooldownItems[itemId] = info
    end
end

--------------------------------------------------------------------------------
-- Query API
--------------------------------------------------------------------------------

--- Get all registered professions
-- @return table Map of professionKey -> profession data
function CraftLib:GetProfessions()
    return self.professions
end

--- Get a specific profession by key
-- @param professionKey string
-- @return table|nil Profession data or nil if not found
function CraftLib:GetProfession(professionKey)
    return self.professions[professionKey]
end

--- Get all recipes for a profession
-- @param professionKey string
-- @return table Array of recipe data
function CraftLib:GetRecipes(professionKey)
    local profession = self.professions[professionKey]
    return profession and profession.recipes or {}
end

--- Get recipes available at a specific skill level
-- @param professionKey string
-- @param skillLevel number Current skill level
-- @return table Array of available recipes
function CraftLib:GetAvailableRecipes(professionKey, skillLevel)
    local recipes = self:GetRecipes(professionKey)
    local available = {}

    for _, recipe in ipairs(recipes) do
        if recipe.skillRequired <= skillLevel then
            table.insert(available, recipe)
        end
    end

    return available
end

--- Get recipe by spell ID
-- @param professionKey string
-- @param spellId number
-- @return table|nil Recipe data or nil
function CraftLib:GetRecipeBySpellId(professionKey, spellId)
    local recipes = self:GetRecipes(professionKey)

    for _, recipe in ipairs(recipes) do
        if recipe.id == spellId then
            return recipe
        end
    end

    return nil
end

--- Get recipe by crafted item ID
-- @param itemId number
-- @return table|nil Recipe data or nil
function CraftLib:GetRecipeByItemId(itemId)
    return self.items[itemId]
end

--- Get the per-unit vendor BUY price (copper) for a confirmed vendor-stocked reagent.
-- @param itemId number Reagent item ID
-- @return number|nil per-unit copper, or nil if not a confirmed vendor reagent
function CraftLib:GetVendorBuyPrice(itemId)
    -- WHY nil (never 0): downstream a 0 reads as "free", which corrupts the cheapest path.
    -- nil means "not a confirmed vendor reagent - price it some other way" (ADR-004
    -- nil-not-zero contract, mirroring GetRecipeByItemId).
    return self.vendorBuyPrices[itemId]
end

--- Get the cooldown of a recipe that can be crafted only once in a while.
-- @param spellId number Recipe spell ID
-- @return number|nil seconds (3600 or more), or nil when it has no cooldown or a shorter one
function CraftLib:GetRecipeCooldown(spellId)
    return self.recipeCooldowns[spellId]
end

--- Get the cooldown behind a material that only a long-cooldown spell makes.
-- @param itemId number
-- @return table|nil { seconds, via }: via is the itemId of the listed material it is made
--   from (Cured Rugged Hide: Refined Deeprock Salt), nil when its own maker has the
--   cooldown. Shared data: do not modify.
function CraftLib:GetCooldownItem(itemId)
    return self.cooldownItems[itemId]
end

--- Get all recipes that produce a given item (reverse lookup)
-- @param itemId number The item ID to look up
-- @return table|nil Array of {recipe, professionKey, yield} or nil if not craftable
function CraftLib:GetRecipeByProduct(itemId)
    return self.productIndex[itemId]
end

--- Get difficulty color for a recipe at given skill level
-- @param recipe table Recipe data
-- @param skillLevel number Current skill level
-- @return string "orange", "yellow", "green", or "gray"
function CraftLib:GetRecipeDifficulty(recipe, skillLevel)
    local range = recipe.skillRange
    if not range then return "gray" end

    if skillLevel < range.yellow then
        return "orange"
    elseif skillLevel < range.green then
        return "yellow"
    elseif skillLevel < range.gray then
        return "green"
    else
        return "gray"
    end
end

--- Check if CraftLib is loaded and has data
-- @return boolean
function CraftLib:IsReady()
    -- false on an unsupported client (nothing ever registers there).
    return next(self.professions) ~= nil
end

--------------------------------------------------------------------------------
-- Global access
--------------------------------------------------------------------------------

-- Make CraftLib globally accessible
_G.CraftLib = CraftLib

--------------------------------------------------------------------------------
-- Initialization
--------------------------------------------------------------------------------

local frame = CreateFrame("Frame")
frame:RegisterEvent("ADDON_LOADED")
frame:SetScript("OnEvent", function(self, event, loadedAddon)
    if loadedAddon == ADDON_NAME then
        -- Resolved here, not at file load: C_AddOns.GetAddOnMetadata is absent on older
        -- clients, which expose the global GetAddOnMetadata instead.
        local getMeta = (C_AddOns and C_AddOns.GetAddOnMetadata) or GetAddOnMetadata
        local version = (getMeta and getMeta(ADDON_NAME, "Version")) or "?"
        if CraftLib.activeProfile then
            print("|cff33ff99CraftLib|r v" .. version .. " loaded.")
        else
            print("|cff33ff99CraftLib|r v" .. version .. " - this game client (interface "
                .. tostring(GetInterfaceNumber() or "unknown") .. ") is not supported; no recipe data loaded.")
        end
        self:UnregisterEvent("ADDON_LOADED")
    end
end)
