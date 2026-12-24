# CraftLib Schema Documentation

CraftLib provides a comprehensive crafting recipe database for WoW addons.

## Quick Start

```lua
-- Check if CraftLib is available
if CraftLib and CraftLib:IsReady() then
    local recipes = CraftLib:GetRecipes("firstAid")
    for _, recipe in ipairs(recipes) do
        print(recipe.name, recipe.skillRequired)
    end
end
```

## API Reference

### Query Functions

| Function | Returns | Description |
|----------|---------|-------------|
| `CraftLib:IsReady()` | boolean | Check if CraftLib has loaded data; always `false` on an unsupported client |
| `CraftLib:GetActiveProfile()` | string/nil | `"VANILLA"`, `"TBC"`, `"WOTLK"`, `"SOD"` or `"FOREVER"`; `nil` on an unsupported client |
| `CraftLib:GetActiveFlavor()` | string/nil | Back-compat `"DEFAULT"` or `"SOD"`; `nil` on an unsupported client |
| `CraftLib:GetProfessions()` | table | All registered professions |
| `CraftLib:GetProfession(key)` | table/nil | Single profession by key |
| `CraftLib:GetRecipes(key)` | table | All recipes for a profession |
| `CraftLib:GetAvailableRecipes(key, level)` | table | Recipes available at skill level |
| `CraftLib:GetRecipeBySpellId(key, id)` | table/nil | Find recipe by spell ID |
| `CraftLib:GetRecipeByItemId(itemId)` | table/nil | Find recipe by crafted item ID |
| `CraftLib:GetRecipeByProduct(itemId)` | table/nil | Find all recipes that produce an item |
| `CraftLib:GetRecipeDifficulty(recipe, level)` | string | "orange"/"yellow"/"green"/"gray" |
| `CraftLib:GetVendorBuyPrice(itemId)` | number/nil | Per-unit vendor BUY price (copper), or nil |
| `CraftLib:GetRecipeCooldown(spellId)` | number/nil | Cooldown of a recipe in seconds when it is one hour or more, else nil |
| `CraftLib:GetCooldownItem(itemId)` | table/nil | `{ seconds, via }` for a material only a long-cooldown spell makes, else nil |

### Unsupported clients

The client is identified by its interface number: 1.15.x, 2.5.x, 3.3.5a / 3.4.x, 3.80.x and WoW
Forever 1.60 (interface 16000-19999, profile `FOREVER`) are supported. On any other client CraftLib loads no recipe data, `IsReady()` returns `false`, and
`GetActiveProfile()` / `GetActiveFlavor()` return `nil` (check `IsReady()` first; never assume a
profile). A chat message at login states that the client is not supported.

### Vendor Buy Prices

`CraftLib:GetVendorBuyPrice(itemId)` returns the per-unit vendor BUY price in copper for a
confirmed vendor-stocked crafting reagent (thread, vials, dyes, salt, spices, flux, coal), or
`nil` for everything else. The return is `nil` and never `0` or `{}` (ADR-004 nil-not-zero): a
`0` would read downstream as "free" and corrupt a cost calculation, so absence is signalled by
`nil`, meaning "not a confirmed vendor reagent - price it some other way".

How the table is built (build-time, not shipped):

- Membership is a curated, in-game-verified allowlist in `Data/Sources/vendor_reagents.json`.
  `BuyPrice > 0` is NOT a vendor-stock signal - roughly 73% of all items carry an intrinsic
  buy price (including world-drop cloth, gathered herbs, mined ore and smelted bars), so
  vendor-buyability is determined ONLY by allowlist membership.
- The per-unit price is derived from game data as `round(BuyPrice / VendorStackCount)`. DB2
  `BuyPrice` is the price for one vendor-stack BATCH (vials sell in stacks of 5), so the raw
  value is divided by the stack size to get a true per-unit cost.
- The generated table ships as `Data/<Flavor>/VendorPrices.lua` and is registered via the
  internal `CraftLib:RegisterVendorPrices({ flavor, prices })`, which is flavor-guarded exactly
  like `RegisterProfession` (the SoD file carries `flavor = "SOD"`; the DEFAULT/TBC file omits
  it). Prices are the undiscounted base values; a consumer with live merchant data (reputation
  or faction discounts) should prefer that over this fallback.

### Cooldowns

`CraftLib:GetRecipeCooldown(spellId)` returns the cooldown in seconds of a recipe that can be
crafted only once in a while (Mooncloth, transmutes), or `nil`. Only cooldowns of one hour or more
are listed, so `nil` means "none, or a short one".

`CraftLib:GetCooldownItem(itemId)` returns `{ seconds = n, via = itemId }` for a material that only
such a spell makes, or `nil`. `via` is set when the material has no cooldown of its own but is made
from another listed one (Cured Rugged Hide, via Refined Deeprock Salt); one that takes several of it has that many times
the seconds (Arcanite Rod, three Arcanite Bars). Treat the table as read-only.

How the tables are built (build-time, not shipped):

- Recipes: for every shipped recipe, the larger of `RecoveryTime` and `CategoryRecoveryTime` in the
  client's own `SpellCooldowns` table. The values differ per client.
- Materials: membership is a hand-reviewed list, `Data/Sources/cooldown_items.json`, because game
  data does not say what else drops an item; the seconds come from the maker's `SpellCooldowns`
  and `ItemEffect` rows. A material whose maker has no long cooldown on a client is absent there
  (WotLK lists none).
- The generated table ships as `Data/<Bucket>/Cooldowns.lua` and is registered via the internal
  `CraftLib:RegisterCooldowns({ profile, recipes, items })`, which registers only on the matching
  client profile.

### Profession Keys

| Key | Profession |
|-----|------------|
| `alchemy` | Alchemy |
| `blacksmithing` | Blacksmithing |
| `cooking` | Cooking |
| `enchanting` | Enchanting |
| `engineering` | Engineering |
| `firstAid` | First Aid |
| `jewelcrafting` | Jewelcrafting |
| `leatherworking` | Leatherworking |
| `mining` | Mining (smelting recipes) |
| `tailoring` | Tailoring |

## Data Schema

### Profession Object

```lua
{
    id = 3273,                    -- Profession spell ID
    name = "First Aid",           -- Display name
    expansion = 2,                -- Highest expansion in data (see EXPANSION constants)
    milestones = { 75, 150, ... },-- Skill cap breakpoints
    recipes = { ... },            -- Array of Recipe objects
    specializations = { ... },    -- Optional: the specializations its recipes need (see Specializations)
}
```

### Recipe Object

```lua
{
    -- Required fields
    id = 3275,                    -- Spell ID (unique identifier)
    name = "Linen Bandage",       -- Recipe name
    itemId = 1251,                -- Crafted item ID (nil for enchantments)
    skillRequired = 1,            -- Minimum skill to learn
    skillRange = {                -- Difficulty thresholds
        orange = 1,               -- 100% skillup below this level
        yellow = 30,              -- Skillup chance decreasing (see note)
        green = 45,               -- Skillup chance low (see note)
        gray = 55,                -- 0% skillup at and above
    },
    reagents = {                  -- Array of Reagent objects
        { itemId = 2589, name = "Linen Cloth", count = 1 },
    },
    source = { ... },             -- How to obtain recipe (see Source Object below)
    tools = { ... },              -- Optional, Forever only: required tools (see Tools below)
    specialization = { ... },     -- Optional: the specialization needed to learn it (see Specializations)
    expansion = 1,                -- Which expansion added this
}
```

> **Note:** `itemId` is `nil` for enchanting recipes that apply effects to gear rather than creating items. Consumer addons should handle `recipe.itemId` being `nil`.

### Source Object

The `source` field describes how to obtain a recipe. Structure varies by type:

**Trainer Source:**
```lua
{
    type = "trainer",
    npcName = "Any Cooking Trainer",  -- Generic trainer name
    trainingCost = 5000,              -- Cost in copper (optional, nil if unknown)
}
```

**Vendor Source:**
```lua
{
    type = "vendor",
    itemId = 6325,                    -- Recipe item ID sold by vendor
    cost = 3400,                      -- Cost in copper
}
```

**Quest Source:**
```lua
{
    type = "quest",
    itemId = 16112,                   -- Recipe item ID (quest reward)
}
```

**Drop Source:**
```lua
{
    type = "drop",
    itemId = 16045,                   -- Recipe item ID (world drop)
}
```

**Starter Source:**
```lua
{
    type = "starter",                     -- Auto-learned when profession is trained
}
```

**Discovery Source:**
```lua
{
    type = "discovery",               -- Learned via a world object or puzzle, not bought/trained
                                      -- (e.g. the SoD New Avalon Mage Tower enchant formulas)
    itemId = 241191,                  -- Formula/recipe item ID (optional; nil for puzzle-only recipes)
}
```

**Reputation Source:**
```lua
{
    type = "reputation",
    factionId = 1234,                 -- Faction ID
    factionName = "Faction Name",     -- Display name
    level = "Revered",                -- Friendly, Honored, Revered, Exalted
    itemId = 6325,                    -- Recipe item ID
    cost = 3400,                      -- Cost in copper
}
```

**Unknown Source (Forever only):**
```lua
{
    type = "unknown",
    itemId = 12345,                   -- Teaching item ID (always present)
}
```
The source is not established. The recipe is usable only when learned, owned or bought; it is a
marker, never a cost claim. Consumers must not price it as free or assume a trainer.

#### Evidence (Forever only)

Every source of the WoW Forever data also says what it rests on, because much of what is written
about these recipes was written about another client. The other buckets carry none of these fields.

```lua
{
    type = "vendor",
    itemId = 4300,
    cost = 500,
    certainty = "INGAME",             -- What proves this entry (always present)
    typeFrom = "WIKI",                -- Optional: what the type rests on, when that is weaker
    classic = true,                   -- Optional: the page marks it as an old Classic recipe
}
```

| `certainty` | What it rests on | Evidence for WoW Forever? |
|---|---|---|
| `INGAME` | Seen in play: a character knows the recipe, or a trainer offered it | Yes: it can be had. With `typeFrom`, *how* rests on that weaker source |
| `DB2` | The client data of the build | The recipe and its pattern are in the game's data; not that they can be had yet |
| `GUIDE` | Wowhead's WoW Forever guides | Yes, as written by hand there |
| `WIKI` | The Warcraft Wiki's WoW Forever recipe page | Yes, unless `classic` is set |
| `WIKI` with `classic = true` | A row that page marks as an old Classic recipe | No: the source may be the Classic record carried over |
| `CROSS` | The Vanilla / Season of Discovery data | No: the Classic record only |
| `MANUAL` | Entered by a maintainer, with the reason in the sources | As the reason says |

`typeFrom` takes the same strings. A recipe whose `type` is `unknown` and whose certainty is `DB2`
is new in a client build and not verified by anything else yet.

**Currency cost (Forever only):** a vendor or reputation source bought with a non-copper currency carries
```lua
currency = { name = "Merchant's Favor", amount = 20 },
```
and has NO `cost` key. A missing `cost` means "not payable in copper", never free.

### Tools (Forever only)

`recipe.tools` lists what the crafter must hold, each entry either a tool category or one item:
```lua
tools = { { categoryId = 162, name = "Blacksmith Hammer" }, { itemId = 2901, name = "Mining Pick" } }
```
A `categoryId` entry is satisfied by any item of that category. To find the recipe that makes a tool
item, use `CraftLib:GetRecipeByProduct(itemId)`. The Classic buckets do not carry tools yet.

### Specializations

Some recipes can only be learned by a character that knows a specialization of the profession
(Tribal Leatherworking, Armorsmith, Gnomish Engineer, ...). The game says so on the teaching item:
its required spell (`ItemSparse.RequiredAbility`) is a spell of the profession's own skill line.
`recipe.specialization` has one of three states:

```lua
specialization = { spellId = 10660, name = "Tribal Leatherworking" }, -- needs that spell
specialization = { unknown = true },  -- the build has no data for the teaching item: not known
-- no field: the data says no specialization is needed
```

`unknown` is not "none": a consumer that cannot tell should treat the recipe as not learnable
until known (or learned). The requirement is read from the teaching item a source names
(`source.itemId`). A recipe without one (taught by a trainer) is judged by the item it crafts: when
that item can only be used with a specialization of the profession, the recipe carries it (in every
build where both items name one, they name the same). A trainer recipe whose crafted item names none
carries no field.

A profession lists the specializations its recipes need, sorted by spell id:
```lua
specializations = { { spellId = 10656, name = "Dragonscale Leatherworking" }, { spellId = 10658, name = "Elemental Leatherworking" } }
```
Which buckets carry it depends on what their build's item data says: on Forever and Season of
Discovery, Leatherworking, Blacksmithing and Engineering (the patterns and plans, and the Goblin /
Gnomish teleporters taught by trainers); on TBC and WotLK, Blacksmithing, Leatherworking, Tailoring and
Engineering (the TBC build dropped the requirement from the old Classic patterns; the TBC
specialization recipes taught by trainers carry it through their crafted items); on Vanilla, the three
trainer-taught Goblin / Gnomish devices (its sources name no teaching items). Recipes marked `unknown`:
23 on Forever, 3 on TBC (Leatherworking and Jewelcrafting).

### Reagent Object

```lua
{
    itemId = 2589,                -- Item ID (required)
    name = "Linen Cloth",         -- Display name (optional, for readability)
    count = 1,                    -- Quantity required
}
```

## Constants

Access via `CraftLib.Constants`:

```lua
-- Expansions (FOREVER = 13 and SOD = 12 are parallel rulesets selected by profile)
CraftLib.Constants.EXPANSION.VANILLA  -- 1
CraftLib.Constants.EXPANSION.TBC      -- 2
CraftLib.Constants.EXPANSION.WOTLK    -- 3
-- ... etc

-- Source types
CraftLib.Constants.SOURCE_TYPE.TRAINER
CraftLib.Constants.SOURCE_TYPE.VENDOR
CraftLib.Constants.SOURCE_TYPE.DROP
CraftLib.Constants.SOURCE_TYPE.REPUTATION
CraftLib.Constants.SOURCE_TYPE.QUEST
CraftLib.Constants.SOURCE_TYPE.STARTER
CraftLib.Constants.SOURCE_TYPE.UNKNOWN    -- Forever only
CraftLib.Constants.SOURCE_TYPE.DISCOVERY  -- reserved
CraftLib.Constants.SOURCE_TYPE.WORLD_DROP -- reserved

-- Profession IDs
CraftLib.Constants.PROFESSION_ID.FIRST_AID  -- 3273
CraftLib.Constants.PROFESSION_ID.COOKING    -- 2550
-- ... etc
```

## Example: Calculate Material Cost

```lua
local function GetRecipeMaterials(professionKey, spellId)
    local recipe = CraftLib:GetRecipeBySpellId(professionKey, spellId)
    if not recipe then return nil end

    local materials = {}
    for _, reagent in ipairs(recipe.reagents) do
        materials[reagent.itemId] = reagent.count
    end
    return materials
end
```

## Example: Find Cheapest Recipe at Skill Level

```lua
local function FindOrangeRecipes(professionKey, skillLevel)
    local recipes = CraftLib:GetAvailableRecipes(professionKey, skillLevel)
    local orange = {}

    for _, recipe in ipairs(recipes) do
        if CraftLib:GetRecipeDifficulty(recipe, skillLevel) == "orange" then
            table.insert(orange, recipe)
        end
    end

    return orange
end
```

## Example: Find Craftable Alternatives (Reverse Lookup)

```lua
-- Check if an item can be crafted instead of bought
local function GetCraftableAlternatives(itemId)
    local results = CraftLib:GetRecipeByProduct(itemId)
    if not results then return nil end

    -- results is an array of { recipe, professionKey, yield }
    for _, entry in ipairs(results) do
        print(string.format(
            "%s can be crafted via %s (yields %d)",
            entry.recipe.name,
            entry.professionKey,
            entry.yield
        ))
    end

    return results
end
```

## Difficulty Note

`orange` is the skill a recipe is learned at (`skillRequired` follows it). On WoW Forever a few recipes are learned after their yellow threshold, so `orange` may be greater than `yellow` there (always below `gray`): such a recipe is yellow, or already green, from the moment it is learned. Use `yellow`, `green` and `gray` for the color, as `GetRecipeDifficulty` does.

The `skillRange` thresholds define color boundaries, not fixed probabilities. The actual skillup formula is continuous:

```
chance = (gray - currentSkill) / (gray - yellow)
```

- **Orange** (below yellow): 100% skillup
- **Yellow** (yellow to green): Chance decreases from 100% to ~50%
- **Green** (green to gray): Chance decreases from ~50% to 0%
- **Gray** (at or above gray): 0% skillup

CraftLib provides the raw threshold values. Consumer addons (like LazyProf) implement the probability formula.
