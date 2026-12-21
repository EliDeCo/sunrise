//! End-to-end worldgen session lifecycle tests: startup FeatureFlags, explicit world close, and second-world isolation.
use crate::game::native_entity_refs::tests::with_game_at;
use crate::game::world_loading::WorldRequest;
use mod_api::{
    BlockPart, CanSurviveEvent, CanSustainPlantEvent, Hooks, LevelSide, MayPlaceOnEvent, ModEntry,
    Mods, Registrar, RegistrationContext,
};
use std::sync::{Arc, Mutex, PoisonError};
use sunrise_core::position::ChunkPos;
use sunrise_core::prepared_test_support::{SERVER_INPUTS, WORLDGEN_INPUTS};
use sunrise_gameplay_common::game::native_lifecycle_common::NativeLifecycleCommonGameExt1 as _;
use sunrise_gameplay_common::game::{native_worldgen_parts, native_worldgen_survive};
use sunrise_sim::save::WorldPreset;
use sunrise_sim::vanillagen::VanillaTerrain;
use sunrise_sim::world_options::{FlatSettings, WorldOptions};
use sunrise_world::native_load_context::WorldgenContext;
use sunrise_world::native_survival_hooks::{SurvivalHookMask, with_test_hooks};
use sunrise_world::native_worldgen_hooks::{
    context as worldgen_context, replace_context, with_test_feature,
};

struct RestoreContext(Option<Arc<WorldgenContext>>);
impl Drop for RestoreContext {
    fn drop(&mut self) {
        replace_context(self.0.take());
    }
}

struct ClearInstalledParts;
impl Drop for ClearInstalledParts {
    fn drop(&mut self) {
        let _ = sunrise_gameplay_common::game::api_values::install_parts(&[]);
    }
}

struct SessionObserver(Arc<Mutex<Vec<bool>>>);

impl SessionObserver {
    fn record(&self, level: LevelSide<'_>) {
        let LevelSide::Server(level) = level else {
            panic!("worldgen survival Part ran without a server LevelHost");
        };
        let enabled = level.enabled_features().contains("redstone_experiments");
        self.0
            .lock()
            .unwrap_or_else(PoisonError::into_inner)
            .push(enabled);
    }
}

#[mod_api::sunrise_part]
impl BlockPart for SessionObserver {
    fn can_survive(&self, level: LevelSide<'_>, _: &mut CanSurviveEvent) -> Option<bool> {
        self.record(level);
        None
    }
    fn can_sustain_plant(
        &self,
        level: LevelSide<'_>,
        _: &mut CanSustainPlantEvent,
    ) -> Option<bool> {
        self.record(level);
        None
    }
    fn may_place_on(&self, level: LevelSide<'_>, _: &mut MayPlaceOnEvent) -> Option<bool> {
        self.record(level);
        None
    }
}

struct SessionMod(Arc<Mutex<Vec<bool>>>);

#[mod_api::__subscriptions]
impl Hooks for SessionMod {
    fn register(&self, r: &mut dyn Registrar, _: &RegistrationContext) {
        r.block_part_tag(
            "minecraft:supports_vegetation",
            SessionObserver(self.0.clone()),
        );
    }
}

fn decorate_and_take(terrain: &VanillaTerrain, seen: &Mutex<Vec<bool>>) -> Vec<bool> {
    seen.lock().unwrap_or_else(PoisonError::into_inner).clear();
    with_test_hooks(native_worldgen_survive::HOOKS, || {
        with_test_feature(native_worldgen_parts::feature, || {
            let mut worker = terrain.new_worker();
            let mut region: Vec<_> = (0..9)
                .map(|i| {
                    let pos = ChunkPos::new(i % 3 - 1, i / 3 - 1);
                    worker.generate_proto(pos).unwrap()
                })
                .collect();
            let region: &mut [_; 9] = region.as_mut_slice().try_into().unwrap();
            worker.decorate(region).unwrap();
        });
    });
    std::mem::take(&mut *seen.lock().unwrap_or_else(PoisonError::into_inner))
}

fn flat_plains_options() -> WorldOptions {
    WorldOptions {
        world_type: WorldPreset::Flat,
        flat_settings: Some(FlatSettings {
            features: true,
            structure_overrides: Vec::new(),
            ..FlatSettings::default()
        }),
        structures: false,
        ..WorldOptions::default()
    }
}

#[test]
#[ignore = "daily"]
fn worldgen_session_publishes_startup_features_retires_on_close_and_isolates_next_world() {
    let _publishing = native_worldgen_parts::PUBLISHING
        .lock()
        .unwrap_or_else(PoisonError::into_inner);
    let _restore_context = RestoreContext(worldgen_context());
    let seen = Arc::new(Mutex::new(Vec::new()));
    let mods: Mods = vec![ModEntry::new(
        "worldgen_session_test",
        Box::new(SessionMod(seen.clone())),
    )]
    .into();
    let root = crate::prepared_test_root::prepared_root(&[SERVER_INPUTS, WORLDGEN_INPUTS]);

    mod_platform::testing::with_mods(mods.clone(), || {
        mod_platform::__private::test_platform::install();
        sunrise_gameplay_common::game::api_values::install_parts(&mods).unwrap();
        let _clear_parts = ClearInstalledParts;
        with_game_at(root, |game| {
            game.with_turn(|game, lp| {
                let options = flat_plains_options();

                // World 1: experimental flag enabled before any `/reload`.
                let save_one = tempfile::tempdir().unwrap();
                let mut request_one = WorldRequest::new(
                    "worldgen_session_1",
                    Some("Worldgen session 1"),
                    Some(1),
                    false,
                    Some(&options),
                    game.common.level.rule_registry.clone(),
                )
                .unwrap();
                request_one.save_root = save_one.path().to_path_buf();
                let mut prepared_one = game.prepare_world_and_rules(request_one).unwrap();
                prepared_one.level.enabled_features = vec![
                    "minecraft:vanilla".to_owned(),
                    "minecraft:redstone_experiments".to_owned(),
                ]
                .into();
                game.native_lifecycle_open_started(lp);
                game.finish_open_world(lp, prepared_one).unwrap();

                let world1_terrain = lp
                    .common
                    .lv
                    .end
                    .locator()
                    .expect("flat world with features has a VanillaTerrain locator");
                let world1_seen = decorate_and_take(&world1_terrain, &seen);
                assert!(
                    !world1_seen.is_empty(),
                    "initial decoration before reload must invoke survival Parts",
                );
                assert!(
                    world1_seen.iter().all(|&enabled| enabled),
                    "initial decoration before reload must observe redstone_experiments: {world1_seen:?}",
                );

                // Explicit close retires publication while `ServerGame` stays alive.
                game.finish_close_world_server().unwrap();
                assert!(
                    native_worldgen_parts::index().is_none(),
                    "closing the world must retire its worldgen publication while ServerGame stays alive",
                );
                assert_eq!(
                    (native_worldgen_survive::HOOKS.listened)(),
                    SurvivalHookMask::NONE
                );
                let closed_seen = decorate_and_take(&world1_terrain, &seen);
                assert!(
                    closed_seen.is_empty(),
                    "stale World 1 terrain must not invoke survival Parts after explicit close: {closed_seen:?}",
                );

                // World 2 on the same `ServerGame` with vanilla-only flags stays isolated from World 1's terrain.
                assert!(game.server_lifecycle_world_closed(lp).is_empty());
                let save_two = tempfile::tempdir().unwrap();
                let mut request_two = WorldRequest::new(
                    "worldgen_session_2",
                    Some("Worldgen session 2"),
                    Some(2),
                    false,
                    Some(&options),
                    game.common.level.rule_registry.clone(),
                )
                .unwrap();
                request_two.save_root = save_two.path().to_path_buf();
                let mut prepared_two = game.prepare_world_and_rules(request_two).unwrap();
                prepared_two.level.enabled_features = vec!["minecraft:vanilla".to_owned()].into();
                game.native_lifecycle_open_started(lp);
                game.finish_open_world(lp, prepared_two).unwrap();

                let world2_terrain = lp
                    .common
                    .lv
                    .end
                    .locator()
                    .expect("second flat world has a VanillaTerrain locator");
                assert!(
                    !Arc::ptr_eq(&world1_terrain, &world2_terrain),
                    "second world must have a distinct terrain instance",
                );
                let stale_seen = decorate_and_take(&world1_terrain, &seen);
                assert!(
                    stale_seen.is_empty(),
                    "stale World 1 terrain must stay isolated from World 2's publication: {stale_seen:?}",
                );
                let world2_seen = decorate_and_take(&world2_terrain, &seen);
                assert!(
                    !world2_seen.is_empty(),
                    "World 2 decoration must invoke survival Parts",
                );
                assert!(
                    world2_seen.iter().all(|&enabled| !enabled),
                    "World 2 must observe redstone_experiments=false: {world2_seen:?}",
                );
            });
        });
    });
}
