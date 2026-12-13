from enum import Enum


class ItemTypes(Enum):
    TwoHandedSword = 1
    OneHandedSword = 2
    TwoHandedAxe = 3
    OneHandedAxe = 4
    TwoHandedStaff = 5
    TwoHandedBow = 6
    TwoHandedSpear = 7
    Helmet = 8
    Chest = 9
    Gloves = 10
    Boots = 11
    Leggings = 12
    Shield = 13
    LeftShoulder = 14
    RightShoulder = 15
    Ring = 16
    Amulet = 17
    Food = 18
    Potion = 19
    Pet = 20
    Coins = 21
    Woodcutting = 22
    Mining = 23
    Fishing = 24
    Farming = 25
    Arrows = 26
    Magic = 27
    StreamerToken = 28
    Scroll = 29
    Hat = 30
    Mask = 31
    HeadCovering = 32
    Gathering = 33
    Crafting = 34
    Cooking = 35
    Alchemy = 36
    Boat = 37


class ItemCategory(Enum):
    Weapon = 0
    Armor = 1
    Ring = 2
    Amulet = 3
    Food = 4
    Potion = 5
    Pet = 6
    Resource = 7
    StreamerToken = 8
    Scroll = 9
    Skin = 10
    Cosmetic = 11
    QuestItem = 12
    LootBox = 13
    Vehicle = 14


class ItemMaterials(Enum):
    Bronze = 1
    Iron = 2
    Steel = 3
    Black = 4
    Mithril = 5
    Adamantite = 6
    Rune = 7
    Dragon = 8
    Abraxas = 9
    Phantom = 10
    Lionsbane = 11
    Ether = 12
    Ancient = 13
    Atlarus = 14
    ElderBronze = 15
    ElderIron = 16
    ElderSteel = 17
    ElderBlack = 18
    ElderMithril = 19
    ElderAdamantite = 20
    ElderRune = 21
    ElderDragon = 22
    ElderAbraxas = 23
    ElderPhantom = 24
    ElderLionsbane = 25
    ElderEther = 26
    ElderAncient = 27
    ElderAtlarus = 28
    # Class gear lines (v0.9.7), eight tiers each, in RavenNest's order.
    Apprentice = 29
    Adept = 30
    Conjurer = 31
    Sorcerer = 32
    Warlock = 33
    Archmage = 34
    Voidweaver = 35
    Starcaller = 36
    Acolyte = 37
    Mender = 38
    Cleric = 39
    Priest = 40
    Hierophant = 41
    Saint = 42
    Seraph = 43
    Lightbringer = 44
    Scout = 45
    Tracker = 46
    Hunter = 47
    Stalker = 48
    Pathfinder = 49
    Warden = 50
    Windrunner = 51
    Hawkeye = 52
    Footman = 53
    Mercenary = 54
    Duelist = 55
    Reaver = 56
    Champion = 57
    Warlord = 58
    Bloodsworn = 59
    Godslayer = 60
    Guard = 61
    Sentinel = 62
    Defender = 63
    Bastion = 64
    Juggernaut = 65
    Templar = 66
    Ironclad = 67
    Aegis = 68
    Cutpurse = 69
    Footpad = 70
    Prowler = 71
    Shadowblade = 72
    Nightstalker = 73
    Assassin = 74
    Wraithwalker = 75
    Nightfall = 76
    Brute = 77
    Raider = 78
    Marauder = 79
    Berserker = 80
    Ravager = 81
    Warchief = 82
    Stormborn = 83
    Worldbreaker = 84
    Ashigaru = 85
    Ronin = 86
    Bushi = 87
    Hatamoto = 88
    Kensei = 89
    Daimyo = 90
    Shogun = 91
    Tenno = 92
    Initiate = 93
    Crusader = 94
    Justicar = 95
    Vindicator = 96
    Protector = 97
    Exemplar = 98
    Lightsworn = 99
    Archon = 100
    Blackguard = 101
    Dreadknight = 102
    Oathbreaker = 103
    Doomguard = 104
    Deathlord = 105
    Nightlord = 106
    Voidknight = 107
    Abyssal = 108
    Seeker = 109
    Inquisitor = 110
    Purifier = 111
    Exorcist = 112
    Witchfinder = 113
    Demonhunter = 114
    Nightwatch = 115
    Vanquisher = 116
    Novice = 117
    Disciple = 118
    Ascetic = 119
    Sage = 120
    Mystic = 121
    Enlightened = 122
    Transcendent = 123
    Celestial = 124
    Fledgling = 125
    Trapper = 126
    Houndmaster = 127
    Falconer = 128
    Wildheart = 129
    Packlord = 130
    Primal = 131
    Wyrmkin = 132
    # Event looks' colors (RavenNest 2026-12-13): fixed numbers from 1000, after
    # the class lines
    Yuletide = 1000
    Elfin = 1001


class Skills(Enum):
    Attack = 0
    Defense = 1
    Strength = 2
    Health = 3
    Woodcutting = 4
    Fishing = 5
    Mining = 6
    Crafting = 7
    Cooking = 8
    Farming = 9
    Slayer = 10
    Magic = 11
    Ranged = 12
    Sailing = 13
    Healing = 14
    Gathering = 15
    Alchemy = 16
    Taming = 17
    Melee = 900
    All = 999


class Enchantments(Enum):
    NoneEnchantment = -1
    Attack = 0
    Defense = 1
    Strength = 2
    Health = 3
    Woodcutting = 4
    Fishing = 5
    Mining = 6
    Crafting = 7
    Cooking = 8
    Farming = 9
    Slayer = 10
    Magic = 11
    Ranged = 12
    Sailing = 13
    Healing = 14
    Gathering = 15
    Alchemy = 16
    Power = 17
    Aim = 18
    Armor = 19
    # Combat v2 magical attributes (RavenNest GameData.MagicalAttributes) and the
    # pre-rolled Substitution. On the wire they are CRIT_CHANCE, LIFE_STEAL, ...
    CritChance = 20
    CritDamage = 21
    AttackSpeed = 22
    ArmorPenetration = 23
    LifeSteal = 24
    Thorns = 25
    Threat = 26
    DamageReduction = 27
    Substitution = 28


class Stat(Enum):
    WeaponAim = 0
    WeaponPower = 1
    MagicAim = 2
    MagicPower = 3
    RangedAim = 4
    RangedPower = 5
    ArmorPower = 6


class Effects(Enum):
    NoEffect = 0
    Heal = 1
    Regeneration = 2
    Strength = 3
    Defense = 4
    Dodge = 5
    HitChance = 6
    MovementSpeed = 7
    AttackSpeed = 8
    CastSpeed = 9
    AttackPower = 10
    RangedPower = 11
    MagicPower = 12
    HealingPower = 13
    ExperienceGain = 14
    CriticalHitChance = 15
    InflictPoison = 16
    InflictBleeding = 17
    Burning = 18
    HealthSteal = 19
    Poison = 20
    Bleeding = 21
    Burning2 = 22
    Damage = 23
    ReducedHitChance = 24
    ReducedMovementSpeed = 25
    ReducedAttackSpeed = 26
    ReducedCastSpeed = 27
    IncreasedCriticalHitDamage = 28
    IncreasedFerrySpeed = 29
    RemoveItem = 800
    AddItem = 900
    Teleport = 999


class Islands(Enum):
    Unknown = -2
    Ferry = -1
    Sailing = 0
    Home = 1
    Away = 2
    Ironhill = 3
    Kyo = 4
    Heim = 5
    Atria = 6
    Eldara = 7
    Mangrove = 8
    Ravebridge = 9
    Sea = 10
    War = 11
    # RavenNest's Island.Tower is 11; War is the game's own name, so Tower takes 12 here.
    Tower = 12

    def __bool__(self):
        # Unknown/Sailing/Ferry/Sea mean "not on an island", so `if char.island:` keeps working.
        return self not in (Islands.Unknown, Islands.Sailing, Islands.Ferry, Islands.Sea)


class ClanSkill(Enum):
    Enchanting = 1
    Rookery = 2


class ClanRole(Enum):
    Inactive = 0
    Recruit = 1
    Member = 2
    Officer = 3


class PlayerTask(Enum):
    Woodcutting = 0
    Fishing = 1
    Mining = 2
    Crafting = 3
    Cooking = 4
    Farming = 5
    Gathering = 6
    Brewing = 7
    Fighting = 8
