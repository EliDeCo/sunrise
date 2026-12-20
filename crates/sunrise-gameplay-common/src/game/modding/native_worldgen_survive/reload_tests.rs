//! A real decoration through the installed Parts while the server publishes another generation between every two questions.
use super::*;
use std::cell::Cell;
use std::collections::{HashMap, HashSet};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Barrier, LazyLock, Mutex};
use sunrise_core::position::ChunkPos;
use sunrise_world::native_worldgen_hooks::with_test_feature;
use sunrise_world::worldgen::generator::{GeneratorData, OverworldGenerator};

/// The outermost features entered on this thread, and how deep it is in one.
#[derive(Clone, Copy)]
struct Scope {
    feature: u32,
    depth: u32,
}
thread_local! {
    static SCOPE: Cell<Scope> = const { Cell::new(Scope { feature: 0, depth: 0 }) };
}
fn counted_feature(place: &mut dyn FnMut()) {
    let Scope { feature, depth } = SCOPE.get();
    SCOPE.set(Scope {
        feature: feature + u32::from(depth == 0),
        depth: depth + 1,
    });
    native_worldgen_parts::feature(place);
    let Scope { feature, depth } = SCOPE.get();
    SCOPE.set(Scope {
        feature,
        depth: depth - 1,
    });
}

/// Meets the publisher before and after it publishes the other generation.
static SWAP: LazyLock<Barrier> = LazyLock::new(|| Barrier::new(2));
/// Per question: its feature (None outside one) and whether the tags and the flags read the second generation.
static SEEN: Mutex<Vec<(Option<u32>, bool, bool)>> = Mutex::new(Vec::new());

fn observe(level: LevelSide<'_>) {
    SWAP.wait();
    SWAP.wait();
    let level = server(level);
    let tag = Identifier::parse("test:second").unwrap();
    let tag = level.tags().key(&tag).unwrap();
    let dirt = level.block_state_id("minecraft:dirt").unwrap().block();
    let tagged = level.tags().block_in_tag(dirt, tag.typed()).unwrap();
    let flagged = level.enabled_features().contains("redstone_experiments");
    let Scope { feature, depth } = SCOPE.get();
    let feature = (depth > 0).then_some(feature);
    SEEN.lock().unwrap().push((feature, tagged, flagged));
}

struct Observer;
#[mod_api::sunrise_part]
impl BlockPart for Observer {
    fn can_survive(&self, level: LevelSide<'_>, _: &mut CanSurviveEvent) -> Option<bool> {
        observe(level);
        None
    }
    fn can_sustain_plant(
        &self,
        level: LevelSide<'_>,
        _: &mut CanSustainPlantEvent,
    ) -> Option<bool> {
        observe(level);
        None
    }
    fn may_place_on(&self, level: LevelSide<'_>, _: &mut MayPlaceOnEvent) -> Option<bool> {
        observe(level);
        None
    }
}
struct Meadow;
#[mod_api::__subscriptions]
impl Hooks for Meadow {
    fn register(&self, r: &mut dyn Registrar, _: &RegistrationContext) {
        r.block_part_tag("test:observed", Observer);
    }
}

const OBSERVED: [&str; 12] = [
    "minecraft:grass_block",
    "minecraft:dirt",
    "minecraft:short_grass",
    "minecraft:tall_grass",
    "minecraft:fern",
    "minecraft:large_fern",
    "minecraft:dandelion",
    "minecraft:poppy",
    "minecraft:sugar_cane",
    "minecraft:seagrass",
    "minecraft:brown_mushroom",
    "minecraft:red_mushroom",
];

fn tag_map(entries: &[(&str, &[&str])]) -> HashMap<String, HashSet<String>> {
    entries
        .iter()
        .map(|(tag, blocks)| {
            let blocks = blocks.iter().map(|b| (*b).to_owned()).collect();
            ((*tag).to_owned(), blocks)
        })
        .collect()
}

#[test]
#[ignore = "daily"]
fn every_feature_of_a_decoration_reads_one_generation_while_the_server_reloads() {
    let _publishing = publishing();
    let mods: Mods = vec![ModEntry::new("meadow", Box::new(Meadow))].into();
    mod_platform::testing::with_mods(mods.clone(), || {
        install_parts(&mods).unwrap();
        let root =
            crate::prepared_test_root::prepared_root(&[&["facts.json", "block-behaviours.json"]]);
        let registry: &'static BlockRegistry = Box::leak(Box::new(
            sunrise_world::level::data::load_registry(&root).unwrap(),
        ));
        resolve_block_definitions(registry).unwrap();
        let parts = mod_api::__private::prepare_parts(
            &tag_map(&[("test:observed", &OBSERVED)]),
            &Default::default(),
            mod_api::__private::KnownIds {
                block: &|id| registry.default_state(id).is_some(),
                item: &|_| false,
            },
        )
        .unwrap();
        let load = LoadContext::new(
            DataLoadOrigin::ServerDataLoad,
            Arc::new(LoadInputs::new(
                BTreeMap::new(),
                std::env::temp_dir().join("sunrise-survive-reload"),
            )),
            [],
        );
        sunrise_world::native_worldgen_hooks::publish_context(Arc::new(load.worldgen_context([])));
        let index = block_state::current().unwrap();
        let publisher = Publisher::default();
        let generations: [(_, &[&str]); 2] = [
            (tag_map(&[]), &["minecraft:vanilla"]),
            (
                tag_map(&[("test:second", &["minecraft:dirt"])]),
                &["minecraft:vanilla", "minecraft:redstone_experiments"],
            ),
        ];
        let publish = |second: bool| {
            let (tags, features) = &generations[usize::from(second)];
            native_worldgen_parts::publish(
                &publisher,
                parts.as_ref(),
                &index,
                registry,
                Some(Arc::new(native_worldgen_parts::BlockTagTables::from_map(
                    tags,
                ))),
                features.iter().map(|f| (*f).to_owned()).collect(),
            );
        };
        publish(false);
        let data = GeneratorData::load(&root.join("worldgen"), registry).unwrap();
        let generator = OverworldGenerator::without_structures(data, 0).unwrap();
        let mut worker = generator.worker();
        let mut region: Vec<_> = (0..9)
            .map(|i| {
                let pos = ChunkPos::new(i % 3 - 1, i / 3 - 1);
                worker.generate_proto(pos).unwrap()
            })
            .collect();
        let region: &mut [_; 9] = region.as_mut_slice().try_into().unwrap();

        let done = AtomicBool::new(false);
        std::thread::scope(|scope| {
            scope.spawn(|| {
                let mut second = false;
                loop {
                    SWAP.wait();
                    if done.load(Ordering::SeqCst) {
                        break;
                    }
                    second = !second;
                    publish(second);
                    SWAP.wait();
                }
            });
            struct Finish<'a>(&'a AtomicBool);
            impl Drop for Finish<'_> {
                fn drop(&mut self) {
                    self.0.store(true, Ordering::SeqCst);
                    SWAP.wait();
                }
            }
            let _finish = Finish(&done);
            sunrise_world::native_survival_hooks::with_test_hooks(HOOKS, || {
                with_test_feature(counted_feature, || worker.decorate(region).unwrap())
            });
        });
    });

    let seen = SEEN.lock().unwrap();
    let mut features = BTreeMap::new();
    let mut repeated = 0;
    for &(feature, tagged, flagged) in seen.iter() {
        let feature = feature.expect("every question is asked inside a feature");
        assert_eq!(tagged, flagged, "one snapshot holds the tags and the flags");
        if let Some(first) = features.insert(feature, tagged) {
            assert_eq!(first, tagged, "feature {feature} mixed generations");
            repeated += 1;
        }
    }
    assert!(repeated > 0, "no feature asked twice");
    assert!(features.values().any(|&second| second));
    assert!(features.values().any(|&second| !second));
}
