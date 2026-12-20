//! The survival Parts in a decorating region, through the hooks the executable installs.
use super::*;
use crate::{
    block_placement::BlockPlacementBindings,
    block_survival::part_tests::{Blocks, blocks},
    native_survival_hooks::{NativeSurvivalHooks, SurvivalRead, with_test_hooks},
    worldgen::{
        biome_chunk::BiomeChunk,
        block_predicate::BlockPredicate,
        generator::GenBlockState,
        simple_block::SimpleBlockFeature,
        state_provider::{StateProviderBindings, StateProviderCatalog},
        tags::TagDefinitions,
        terrain::TerrainChunk,
    },
};
use sunrise_core::{level_key::LevelKey, random::LegacyRandom};

fn name(level: &dyn SurvivalRead, state: BlockStateId) -> &'static str {
    level.registry().state(state).unwrap().name.as_str()
}
/// `test:lily` has no rule: its Part wants sand, which it reads from the region.
fn can_survive(level: &dyn SurvivalRead, state: BlockStateId, pos: [i32; 3]) -> SurvivalAnswer {
    assert_eq!(level.level_key(), Some(LevelKey::END));
    assert!(level.is_loaded(pos));
    if name(level, state) != "test:lily" {
        return SurvivalAnswer::Unanswered;
    }
    let below = level.block_state([pos[0], pos[1] - 1, pos[2]]).unwrap();
    SurvivalAnswer::Answer(name(level, below) == "minecraft:sand")
}
/// `test:loam` sustains every plant.
fn can_sustain_plant(
    level: &dyn SurvivalRead,
    _: BlockStateId,
    ground: BlockStateId,
    ground_pos: [i32; 3],
) -> SurvivalAnswer {
    assert_eq!(level.block_state(ground_pos), Some(ground));
    if name(level, ground) == "test:loam" {
        SurvivalAnswer::Answer(true)
    } else {
        SurvivalAnswer::Unanswered
    }
}
/// Dandelions also stand on sand.
fn may_place_on(
    level: &dyn SurvivalRead,
    state: BlockStateId,
    ground: BlockStateId,
    _: [i32; 3],
) -> SurvivalAnswer {
    if [name(level, state), name(level, ground)] == ["minecraft:dandelion", "minecraft:sand"] {
        SurvivalAnswer::Answer(true)
    } else {
        SurvivalAnswer::Unanswered
    }
}
const HOOKS: NativeSurvivalHooks = NativeSurvivalHooks {
    listened: || true,
    can_survive,
    can_sustain_plant,
    may_place_on,
};
/// Hooks of a game whose mods have no survival Part: asking one is a failure.
const SILENT: NativeSurvivalHooks = NativeSurvivalHooks {
    listened: || false,
    can_survive: |_, _, _| panic!("no Part listens"),
    can_sustain_plant: |_, _, _, _| panic!("no Part listens"),
    may_place_on: |_, _, _, _| panic!("no Part listens"),
};

/// The plants placed, each over its own ground.
const PLANTS: [(&str, &str); 7] = [
    ("minecraft:dandelion", "minecraft:dirt"),
    ("minecraft:dandelion", "minecraft:sand"),
    ("minecraft:dandelion", "minecraft:stone"),
    ("minecraft:dandelion", "test:loam"),
    ("test:lily", "minecraft:sand"),
    ("test:lily", "minecraft:stone"),
    ("minecraft:soul_fire", "minecraft:soul_sand"),
];

/// Places each of `PLANTS` with a `minecraft:simple_block` feature in a decorating region. Each
/// answer is whether it was placed, None where its survival could not be answered.
fn placed() -> Vec<Option<bool>> {
    let blocks = blocks();
    let states = PLANTS.map(|(plant, ground)| (blocks.state(plant), blocks.state(ground)));
    let Blocks {
        registry,
        properties,
        support,
        collision,
        survival,
    } = blocks;
    let behavior = BlockBehavior {
        properties,
        support,
        collision,
        survival,
        double_plants: BTreeSet::new(),
        mossy_carpets: BTreeSet::new(),
    };
    let placement = BlockPlacementBindings::new(
        registry,
        &behavior.properties,
        &behavior.double_plants,
        &behavior.mossy_carpets,
    )
    .unwrap();
    let providers =
        StateProviderBindings::new(registry, BTreeSet::new(), &BTreeMap::new()).unwrap();
    let providers_by_name = StateProviderCatalog::from_resources(&BTreeMap::new()).unwrap();
    let gen_states = GenBlockStates::new(
        (0..registry.len())
            .map(|id| {
                let name = &registry.state(BlockStateId(id as u32)).unwrap().name;
                let air = name.ends_with("air");
                GenBlockState {
                    air,
                    air_block: name.as_str() == "minecraft:air",
                    motion: !air,
                    no_leaves: !air,
                    fluid: false,
                }
            })
            .collect(),
    );
    let decoration = Decoration {
        plan: FeatureDecorationPlan::new(vec![]).unwrap(),
        names: Vec::new(),
        features: Vec::new(),
        biome_features: Vec::new(),
        bindings: FeatureBlockBindings::new(registry, BTreeSet::new()).unwrap(),
        weather: None,
        blocks: FeatureBlocks::from_registry(registry).unwrap(),
        catalog: FeatureCatalog::from_resources(
            &BTreeMap::new(),
            &BTreeMap::new(),
            &TagDefinitions::default(),
        )
        .unwrap(),
        named: Default::default(),
        postprocess_self: Vec::new(),
        postprocess_above: Vec::new(),
        top_layers: Vec::new(),
    };
    let mut chunks = Vec::new();
    let mut biomes = Vec::new();
    for z in -1..=1 {
        for x in -1..=1 {
            let pos = ChunkPos::new(x, z);
            let mut chunk = TerrainChunk::new(pos, -64, 128, registry, gen_states.clone()).unwrap();
            chunk.set_generation_stage(PreLightChunkStage::Terrain);
            chunks.push(chunk);
            biomes.push(BiomeChunk::new(pos, -64, 128, BiomeId(0)).unwrap());
        }
    }
    let center = ChunkPos::new(0, 0);
    let biome_quarts = biomes[4].quart_range();
    let mut random = LegacyRandom::new(0);
    let mut world = World {
        full: Vec::new(),
        dependencies: None,
        block_entities: Vec::new(),
        entities: Vec::new(),
        level_random: &mut random,
        structure_mobs: None,
        starts: Vec::new(),
        biome_names: &[],
        biome_keys: Arc::new(mod_api::__private::BiomeKeys::new(0, [])),
        monster_room_mobs: None,
        blocks: Some(&behavior),
        region: TerrainRegion::new(chunks, WorldGenerationContext::new(-64, 128, 0))
            .unwrap()
            .with_level_key(Some(LevelKey::END)),
        biomes: BiomeRegion::new(biomes, obfuscate_seed(0)).unwrap(),
        zone: GenerationWriteZone::new(center, FEATURES_WRITE_RADIUS),
        center,
        uniform_biomes: Vec::new(),
        biome_quarts,
        decoration: &decoration,
        temperatures: &mut [],
        behaviours: None,
        build: (-64, 64),
        shape_ticks: std::cell::RefCell::new(crate::level::Ticks::new(0)),
        last_tag: None,
        floor_bounds: [None; 9],
        shape_capture: Default::default(),
        ore_scratch: None,
    };
    let mut answers = Vec::new();
    for (x, ((plant, _), (state, ground))) in (0..).zip(PLANTS.into_iter().zip(states)) {
        let pos = [x, 1, 0];
        assert!(world.set_block([x, 0, 0], ground, 2).unwrap());
        // A `would_survive` predicate asks the same question as the feature.
        let predicate = BlockPredicate::WouldSurvive {
            state,
            offset: [0; 3],
        };
        let would_survive = predicate.test(&mut world, pos).ok();
        let feature = SimpleBlockFeature::from_json(
            &format!(r#"{{"to_place":{{"type":"minecraft:simple","state":{{"id":"{plant}"}}}}}}"#),
            &providers,
            &providers_by_name,
            &placement,
        )
        .unwrap();
        let placed = feature
            .place(&mut world, &mut LegacyRandom::new(1), pos)
            .ok();
        assert_eq!(placed, would_survive, "{plant}");
        assert_eq!(
            world.block(pos).unwrap() == state,
            placed == Some(true),
            "{plant}"
        );
        answers.push(placed);
    }
    answers
}

#[test]
fn a_decorating_region_places_what_the_survival_parts_allow() {
    let expected = [true, true, false, true, true, false, true].map(Some);
    assert_eq!(with_test_hooks(HOOKS, placed), expected);
    // A worldgen worker answers as the server thread does.
    let worker = std::thread::spawn(|| with_test_hooks(HOOKS, placed));
    assert_eq!(worker.join().unwrap(), expected);
}

#[test]
fn a_decorating_region_without_survival_parts_keeps_its_rules() {
    let expected = [
        Some(true),
        Some(false),
        Some(false),
        Some(false),
        None,
        None,
        Some(true),
    ];
    assert_eq!(with_test_hooks(SILENT, placed), expected);
    assert_eq!(placed(), expected);
}
