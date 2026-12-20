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
use std::sync::atomic::{AtomicUsize, Ordering};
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

/// Runs `test` over an empty End region of `registry`, survival read from `blocks` or else `behaviours`.
fn with_region<T>(
    registry: &'static crate::registry::BlockRegistry,
    blocks: Option<&BlockBehavior>,
    behaviours: Option<&crate::level::Behaviours>,
    test: impl FnOnce(&mut World<'_>) -> T,
) -> T {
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
    test(&mut World {
        pinned_hooks: None,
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
        blocks,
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
        behaviours,
        build: (-64, 64),
        shape_ticks: std::cell::RefCell::new(crate::level::Ticks::new(0)),
        last_tag: None,
        floor_bounds: [None; 9],
        shape_capture: Default::default(),
        ore_scratch: None,
    })
}

/// Places each of `PLANTS` with a `minecraft:simple_block` feature; None where survival could not be answered.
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
    with_region(registry, Some(&behavior), None, |world| {
        place_each(world, states, &placement, &providers, &providers_by_name)
    })
}

fn place_each(
    world: &mut World<'_>,
    states: [(BlockStateId, BlockStateId); PLANTS.len()],
    placement: &BlockPlacementBindings<'_>,
    providers: &StateProviderBindings<'_>,
    providers_by_name: &StateProviderCatalog,
) -> Vec<Option<bool>> {
    let mut answers = Vec::new();
    for (x, ((plant, _), (state, ground))) in (0..).zip(PLANTS.into_iter().zip(states)) {
        let pos = [x, 1, 0];
        assert!(world.set_block([x, 0, 0], ground, 2).unwrap());
        // A `would_survive` predicate asks the same question as the feature.
        let predicate = BlockPredicate::WouldSurvive {
            state,
            offset: [0; 3],
        };
        let would_survive = predicate.test(world, pos).ok();
        let feature = SimpleBlockFeature::from_json(
            &format!(r#"{{"to_place":{{"type":"minecraft:simple","state":{{"id":"{plant}"}}}}}}"#),
            providers,
            providers_by_name,
            placement,
        )
        .unwrap();
        let placed = feature.place(world, &mut LegacyRandom::new(1), pos).ok();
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

#[test]
#[ignore = "daily"]
fn shape_reads_answer_only_loaded_positions_with_either_backend() {
    let Blocks {
        registry,
        properties,
        support,
        collision,
        survival,
    } = blocks();
    let behavior = BlockBehavior {
        properties,
        support,
        collision,
        survival,
        double_plants: BTreeSet::new(),
        mossy_carpets: BTreeSet::new(),
    };
    let unloaded = [[0, 64, 0], [0, -65, 0], [512, 0, 0]];
    let reads_nothing = |world: &World<'_>| {
        for pos in unloaded {
            let sturdy = SurvivalRead::face_sturdy(world, pos, Direction::Up, SupportType::Full);
            assert_eq!(sturdy, None, "{pos:?}");
            let shape = SurvivalRead::collision_shape(world, pos);
            assert!(shape.is_none(), "{pos:?}");
        }
    };
    with_region(registry, Some(&behavior), None, |world| {
        reads_nothing(world)
    });

    let root =
        crate::prepared_test_root::prepared_root(&[&["facts.json", "block-behaviours.json"]]);
    let registry: &'static _ =
        Box::leak(Box::new(crate::level::data::load_registry(&root).unwrap()));
    let behaviours = crate::level::Behaviours::load(registry, &root).unwrap();
    let stone = registry.default_state("minecraft:stone").unwrap();
    with_region(registry, None, Some(&behaviours), |world| {
        assert!(world.set_block([0, 0, 0], stone, 2).unwrap());
        for support in [SupportType::Full, SupportType::Center, SupportType::Rigid] {
            let sturdy = SurvivalRead::face_sturdy(world, [0; 3], Direction::Up, support);
            assert_eq!(sturdy, Some(true));
        }
        let shape = SurvivalRead::collision_shape(world, [0; 3]);
        assert!(shape.is_some_and(|shape| !shape.is_empty()));
        reads_nothing(world);
    });
}

#[test]
fn a_running_feature_reads_its_listeners_once() {
    static READ: AtomicUsize = AtomicUsize::new(0);
    const COUNTING: NativeSurvivalHooks = NativeSurvivalHooks {
        listened: || {
            READ.fetch_add(1, Ordering::Relaxed);
            false
        },
        ..SILENT
    };
    let Blocks {
        registry,
        properties,
        support,
        collision,
        survival,
    } = blocks();
    let behavior = BlockBehavior {
        properties,
        support,
        collision,
        survival,
        double_plants: BTreeSet::new(),
        mossy_carpets: BTreeSet::new(),
    };
    with_test_hooks(COUNTING, || {
        with_region(registry, Some(&behavior), None, |world| {
            world.pinned(|world| {
                for _ in 0..3 {
                    assert!(!SurvivalWorld::asks_parts(world));
                }
            });
        });
    });
    assert_eq!(READ.load(Ordering::Relaxed), 1);
}
