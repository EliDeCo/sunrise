//! Vanilla's 7-or-8-tick transfer cooldown rule (`HopperBlockEntity.tryMoveInItem`) when a mod's
//! hopper inserts into a vanilla hopper through `ITEMS` (`insert_from_hopper` /
//! `insert_at_from_hopper`), a wrapped `ITEMS` handler or `STORAGE` (`insert_from_hopper`).
use super::*;
use crate::game::game_tests::tests::{TestServerGame, server_game};
use mod_api::{
    HostTransaction as _, ITEMS, ItemResource, ItemStorage, ResourceHandler, STORAGE, ServerHost,
    resource_util::{CombinedResourceHandler, RangedResourceHandler},
};
use std::sync::Arc;
use sunrise_core::{geometry::Vec3, position::BlockPos};
use sunrise_gameplay_common::game::{
    GameGameExt1 as _, Resources, SideGame as _, chat_common::ChatCommonGameExt1 as _,
    native_entity_refs_common::NativeEntityRefsCommonGameExt1 as _,
};
use sunrise_gameplay_common::hoppers::HopperState;
use sunrise_level::{chunk::Chunk, containers::BlockEntity};
use sunrise_sim::motion::PlayerMotion;

const DEST: [i32; 3] = [4, 64, 4];
const DEST_KEY: (i32, i32, i32) = (4, 64, 4);

fn hopper_game<'a>(resources: &'a mut Option<Arc<Resources>>) -> TestServerGame<'a> {
    let mut fixture = server_game(resources);
    let game = fixture.game_mut();
    game.with_turn(|game, lp| {
        game.build_registries();
        game.set_allow_commands(true);
        for x in -1..=1 {
            for z in -1..=1 {
                let mut chunk = Chunk::empty(x, z);
                chunk.lit = true;
                lp.common.lv.world.chunks.insert((x, z), Arc::new(chunk));
                lp.common
                    .lv
                    .block_ticks
                    .add_empty_chunk(BlockPos::new(x * 16, 0, z * 16).chunk())
                    .unwrap();
            }
        }
        game.hold_console_body(
            lp,
            Box::new(PlayerMotion::new(game.motion, Vec3::new(8.5, 64.0, 8.5))),
        );
        for command in [
            "forceload add 0 0",
            "fill 0 63 0 15 63 15 stone",
            "setblock 4 64 4 minecraft:hopper[facing=down,enabled=true]",
        ] {
            assert!(game.run_command(lp, command), "{command}");
        }
        game.update_chunk_tickets(lp);
    });
    fixture
}

fn stick_resource() -> ItemResource {
    let stack = mod_api::ItemStack::new(
        mod_api::__private::item_key("minecraft:stick").expect("minecraft:stick"),
        1,
    )
    .unwrap();
    ItemResource::of(&stack)
}

fn reset_dest_hopper(
    lp: &mut crate::game::server_side::ServerTurn,
    slot0: Option<ItemStack>,
    cooldown: i32,
    ticked: i64,
) {
    let mut slots = vec![None; 5];
    slots[0] = slot0;
    lp.common
        .lv
        .world
        .block_entities
        .insert(DEST_KEY, BlockEntity::Chest(slots));
    lp.lv
        .hoppers
        .insert(DEST_KEY, HopperState { cooldown, ticked });
}

#[test]
#[ignore = "daily"]
fn hopper_source_insert_sets_seven_or_eight_tick_cooldown_by_build_order() {
    let mut resources = None;
    let mut fixture = hopper_game(&mut resources);
    let game = fixture.game_mut();
    game.with_turn(|game, lp| {
        let level = game.level(lp, "minecraft:overworld").unwrap();
        let stick = stick_resource();

        // Build order 1: target hopper already ticked at tick 100 (dest.ticked >= src.ticked) -> 7.
        reset_dest_hopper(lp, None, 0, 100);
        let items = level
            .capability(&mut game.at(lp), &ITEMS, DEST, None)
            .unwrap();
        let moved = (&mut game.at(lp) as &mut dyn ServerHost)
            .transaction(|host, tx| items.insert_from_hopper(host, tx, &stick, 1, 100));
        assert_eq!(moved, Ok(1));
        assert_eq!(game.hopper_cooldown(lp, DEST_KEY), 7);

        // Build order 2: source hopper ticked at tick 100 before target hopper (dest.ticked == 99) -> 8.
        reset_dest_hopper(lp, None, 0, 99);
        let items = level
            .capability(&mut game.at(lp), &ITEMS, DEST, None)
            .unwrap();
        let moved = (&mut game.at(lp) as &mut dyn ServerHost)
            .transaction(|host, tx| items.insert_from_hopper(host, tx, &stick, 1, 100));
        assert_eq!(moved, Ok(1));
        assert_eq!(game.hopper_cooldown(lp, DEST_KEY), 8);

        // Slot-addressed insert_at_from_hopper follows the exact same 7-vs-8 rule.
        reset_dest_hopper(lp, None, 0, 100);
        let items = level
            .capability(&mut game.at(lp), &ITEMS, DEST, None)
            .unwrap();
        let moved = (&mut game.at(lp) as &mut dyn ServerHost)
            .transaction(|host, tx| items.insert_at_from_hopper(host, tx, 2, &stick, 1, 100));
        assert_eq!(moved, Ok(1));
        assert_eq!(game.hopper_cooldown(lp, DEST_KEY), 7);

        reset_dest_hopper(lp, None, 0, 99);
        let items = level
            .capability(&mut game.at(lp), &ITEMS, DEST, None)
            .unwrap();
        let moved = (&mut game.at(lp) as &mut dyn ServerHost)
            .transaction(|host, tx| items.insert_at_from_hopper(host, tx, 2, &stick, 1, 100));
        assert_eq!(moved, Ok(1));
        assert_eq!(game.hopper_cooldown(lp, DEST_KEY), 8);

        // STORAGE::insert_from_hopper follows the exact same 7-vs-8 rule.
        reset_dest_hopper(lp, None, 0, 100);
        let storage = level
            .capability(&mut game.at(lp), &STORAGE, DEST, None)
            .unwrap();
        let moved = (&mut game.at(lp) as &mut dyn ServerHost)
            .transaction(|host, tx| storage.insert_from_hopper(host, tx, &stick, 1, 100));
        assert_eq!(moved, Ok(1));
        assert_eq!(game.hopper_cooldown(lp, DEST_KEY), 7);

        reset_dest_hopper(lp, None, 0, 99);
        let storage = level
            .capability(&mut game.at(lp), &STORAGE, DEST, None)
            .unwrap();
        let moved = (&mut game.at(lp) as &mut dyn ServerHost)
            .transaction(|host, tx| storage.insert_from_hopper(host, tx, &stick, 1, 100));
        assert_eq!(moved, Ok(1));
        assert_eq!(game.hopper_cooldown(lp, DEST_KEY), 8);

        // Ordinary insert without hopper source always sets 8 even when dest already ticked.
        reset_dest_hopper(lp, None, 0, 100);
        let items = level
            .capability(&mut game.at(lp), &ITEMS, DEST, None)
            .unwrap();
        let moved = (&mut game.at(lp) as &mut dyn ServerHost)
            .transaction(|host, tx| items.insert(host, tx, &stick, 1));
        assert_eq!(moved, Ok(1));
        assert_eq!(game.hopper_cooldown(lp, DEST_KEY), 8);
    });
}

#[test]
#[ignore = "daily"]
fn hopper_source_insert_leaves_filled_or_custom_cooldown_and_rolls_back() {
    let mut resources = None;
    let mut fixture = hopper_game(&mut resources);
    let game = fixture.game_mut();
    game.with_turn(|game, lp| {
        let level = game.level(lp, "minecraft:overworld").unwrap();
        let stick = stick_resource();

        // Non-empty target hopper keeps its existing cooldown in both build orders.
        for (dest_ticked, src_ticked) in [(100, 100), (99, 100)] {
            reset_dest_hopper(
                lp,
                Some(ItemStack::new("minecraft:stick", 1)),
                3,
                dest_ticked,
            );
            let items = level
                .capability(&mut game.at(lp), &ITEMS, DEST, None)
                .unwrap();
            let moved = (&mut game.at(lp) as &mut dyn ServerHost)
                .transaction(|host, tx| items.insert_from_hopper(host, tx, &stick, 1, src_ticked));
            assert_eq!(moved, Ok(1));
            assert_eq!(game.hopper_cooldown(lp, DEST_KEY), 3);
        }

        // Empty target hopper on a custom cooldown (> 8) keeps its custom cooldown.
        reset_dest_hopper(lp, None, 20, 100);
        let items = level
            .capability(&mut game.at(lp), &ITEMS, DEST, None)
            .unwrap();
        let moved = (&mut game.at(lp) as &mut dyn ServerHost)
            .transaction(|host, tx| items.insert_from_hopper(host, tx, &stick, 1, 100));
        assert_eq!(moved, Ok(1));
        assert_eq!(game.hopper_cooldown(lp, DEST_KEY), 20);

        // Aborting the transaction rolls back both the inserted item and the 7-tick cooldown.
        reset_dest_hopper(lp, None, 0, 100);
        let items = level
            .capability(&mut game.at(lp), &ITEMS, DEST, None)
            .unwrap();
        let aborted = (&mut game.at(lp) as &mut dyn ServerHost).transaction(|host, tx| {
            assert_eq!(items.insert_from_hopper(host, tx, &stick, 1, 100), Ok(1));
            Err::<(), ()>(())
        });
        assert!(aborted.is_err());
        assert_eq!(game.hopper_cooldown(lp, DEST_KEY), 0);
        assert!(
            lp.common
                .lv
                .world
                .block_entities
                .get(&DEST_KEY)
                .unwrap()
                .slots()
                .iter()
                .all(Option::is_none)
        );
    });
}

#[test]
#[ignore = "daily"]
fn hopper_source_insert_keeps_its_cooldown_rule_through_wrapped_handlers() {
    let mut resources = None;
    let mut fixture = hopper_game(&mut resources);
    let game = fixture.game_mut();
    game.with_turn(|game, lp| {
        let level = game.level(lp, "minecraft:overworld").unwrap();
        let stick = stick_resource();
        type Wrap = fn(&mut dyn ServerHost, Items) -> Items;
        type Items = Box<dyn ResourceHandler<ItemResource>>;
        let wraps: [(&str, Wrap); 3] = [
            ("combined", |host, items| {
                Box::new(CombinedResourceHandler::new(host, vec![items]))
            }),
            ("ranged", |host, items| {
                Box::new(RangedResourceHandler::of(host, items, 1..4).unwrap())
            }),
            ("ranged over combined", |host, items| {
                let combined = CombinedResourceHandler::new(host, vec![items]);
                Box::new(RangedResourceHandler::of(host, Box::new(combined), 1..4).unwrap())
            }),
        ];
        for (name, wrap) in wraps {
            // The target hopper ticked at or after the source -> 7, before it -> 8.
            for (dest_ticked, cooldown) in [(100, 7), (99, 8)] {
                for slot in [None, Some(2)] {
                    reset_dest_hopper(lp, None, 0, dest_ticked);
                    let items = level
                        .capability(&mut game.at(lp), &ITEMS, DEST, None)
                        .unwrap();
                    let wrapped = wrap(&mut game.at(lp), Box::new(items));
                    let moved = (&mut game.at(lp) as &mut dyn ServerHost).transaction(
                        |host, tx| match slot {
                            Some(slot) => {
                                wrapped.insert_at_from_hopper(host, tx, slot, &stick, 1, 100)
                            }
                            None => wrapped.insert_from_hopper(host, tx, &stick, 1, 100),
                        },
                    );
                    assert_eq!(moved, Ok(1), "{name}, slot {slot:?}");
                    assert_eq!(
                        game.hopper_cooldown(lp, DEST_KEY),
                        cooldown,
                        "{name}, slot {slot:?}, target ticked at {dest_ticked}"
                    );
                }
            }
        }
    });
}
