use super::*;

/// One `use_item` event as `(side, hand, player, player_entity_id)`.
pub(crate) type ItemUser = (LogicalSide, Hand, u128, i32);

pub(crate) fn item_users(observer: &Observer) -> Vec<ItemUser> {
    std::mem::take(&mut observer.0.lock().unwrap().item_users)
}

pub(crate) fn item_observer() -> (Observer, mod_api::Mods) {
    let observer = Observer::default();
    let mods: mod_api::Mods = vec![mod_api::ModEntry::new(
        "item_users",
        Box::new(observer.clone()),
    )]
    .into();
    sunrise_gameplay_common::game::api_values::install_parts(&mods).unwrap();
    (observer, mods)
}

#[cfg(feature = "client")]
#[test]
#[ignore = "daily"]
fn the_item_event_names_this_client_on_a_predicted_use() {
    let (observer, mods) = item_observer();
    mod_platform::testing::with_mods(mods, || {
        with_interaction_client_game(|game, lp| {
            let remote = game.client.remote.as_mut().unwrap();
            remote.profile = 0xC0FF_EE00_0000_0000_0000_0000_0000_002A;
            remote.entity_id = 42;
            lp.common.pl.offhand = Some(ItemStack::new("minecraft:stick", 1));
            for hand in [Hand::Main, Hand::Off] {
                game.remote_use_item(lp, hand);
                assert_eq!(
                    item_users(&observer),
                    [(
                        LogicalSide::Client,
                        hand,
                        0xC0FF_EE00_0000_0000_0000_0000_0000_002A,
                        42
                    )],
                    "{hand:?}"
                );
            }
        });
    });
}

#[cfg(feature = "client")]
mod item_use_slot_prediction_tests {
    use super::*;
    use mod_api::ItemPart;
    use std::sync::atomic::{AtomicU32, Ordering};
    use sunrise_gameplay_common::game::TryIntoApi as _;

    const TOOL_ITEM: &str = "tool_predict:tool";
    const INSTANT_ITEM: &str = "tool_predict:instant";

    fn tagged_stack(item: &str, count: u32, key: &str, value: i32) -> ItemStack {
        let mut stack = ItemStack::new(item, count);
        let mut data = sunrise_core::nbt::Compound::new();
        data.insert(key.into(), sunrise_core::nbt::Tag::Int(value));
        stack.data_mut().set_other(
            "minecraft:custom_data",
            Some(sunrise_core::nbt::Tag::Compound(data)),
        );
        stack
    }

    fn custom_int(stack: Option<&ItemStack>, key: &str) -> Option<i32> {
        let map = stack?.custom_data()?;
        match map.get_str(key)? {
            sunrise_core::nbt::Tag::Int(v) => Some(*v),
            _ => None,
        }
    }

    fn custom_int_api(stack: &mod_api::ItemStack, key: &str) -> Option<i32> {
        let patch = stack.components()?.as_nbt();
        let sunrise_core::nbt::Tag::Compound(map) = patch.get_str("minecraft:custom_data")? else {
            return None;
        };
        match map.get_str(key)? {
            sunrise_core::nbt::Tag::Int(v) => Some(*v),
            _ => None,
        }
    }

    #[derive(Clone, Default)]
    struct ToolPredictMod {
        releases: Arc<AtomicU32>,
        finishes: Arc<AtomicU32>,
        stops: Arc<AtomicU32>,
        use_ticks: Arc<AtomicU32>,
        saw_server_sync_in_tick: Arc<AtomicU32>,
    }

    #[mod_api::__subscriptions]
    impl mod_api::Hooks for ToolPredictMod {
        fn register(&self, r: &mut dyn mod_api::Registrar, _: &mod_api::RegistrationContext) {
            for id in [TOOL_ITEM, INSTANT_ITEM, "minecraft:apple"] {
                let key = r.item_key(id);
                r.item_part(key, self.clone());
            }
        }

        fn items(&self, _: &mod_api::RegistrationContext, event: &mut mod_api::ItemsEvent<'_>) {
            for id in [TOOL_ITEM, INSTANT_ITEM] {
                event
                    .register(mod_api::Item::new(id, "minecraft:stick"))
                    .unwrap();
            }
        }

        fn living_entity_use_item_finish(
            &self,
            host: HostSide<'_>,
            event: &mut mod_api::LivingEntityUseItemFinishEvent<'_>,
        ) {
            let HostSide::Client(host) = host else {
                return;
            };
            self.finishes.fetch_add(1, Ordering::SeqCst);
            let slot = if event.hand == Hand::Off { 40 } else { 0 };
            // Survival count-1 consumable cases:
            if mod_api::__private::item_key_id(event.stack.item()) == Some("minecraft:apple") {
                // Case 1: write the exact same used-up stack back while leaving event.result alone.
                assert!(host.predict_set_inventory_slot(slot, Some(event.stack.clone())));
                // Case 2: if tagged with override_result=1, also replace event.result.
                if custom_int_api(event.stack, "override_result") == Some(1) {
                    *event.result =
                        Some(ItemStack::new("minecraft:stick", 1).try_into_api().unwrap());
                }
                return;
            }
            let done = tagged_stack(TOOL_ITEM, 1, "finished", 1)
                .try_into_api()
                .unwrap();
            assert!(host.predict_set_inventory_slot(slot, Some(done)));
            let byproduct = ItemStack::new("minecraft:emerald", 2)
                .try_into_api()
                .unwrap();
            assert!(host.predict_set_inventory_slot(7, Some(byproduct)));
        }
    }

    #[mod_api::sunrise_part]
    impl ItemPart for ToolPredictMod {
        fn use_duration(&self, _: &dyn mod_api::Host, event: &mut mod_api::UseDurationEvent<'_>) {
            if mod_api::__private::item_key_id(event.stack.item()) == Some(TOOL_ITEM) {
                event.duration = 20;
            }
        }

        fn use_item(
            &self,
            host: HostSide<'_>,
            event: &mut mod_api::UseItemEvent<'_>,
        ) -> Option<Answer> {
            let HostSide::Client(host) = host else {
                return None;
            };
            if mod_api::__private::item_key_id(event.stack.item()) == Some("minecraft:apple") {
                return None;
            }
            // Block writes are NOT open during air item use; only slot prediction is.
            let stone = host.block_state_id("minecraft:stone").unwrap();
            assert!(!host.predict_set_block(
                [0, 64, 0],
                stone,
                mod_api::BlockUpdateFlags::NEIGHBORS,
            ));
            let slot = if event.hand == Hand::Off { 40 } else { 0 };
            if mod_api::__private::item_key_id(event.stack.item()) == Some(INSTANT_ITEM) {
                let swapped = ItemStack::new("minecraft:copper_ingot", 1)
                    .try_into_api()
                    .unwrap();
                assert!(host.predict_set_inventory_slot(slot, Some(swapped)));
                return Some(Answer::Consume);
            }
            let mut data = match event
                .stack
                .components()
                .and_then(|c| c.as_nbt().get_str("minecraft:custom_data"))
            {
                Some(sunrise_core::nbt::Tag::Compound(existing)) => existing.clone(),
                _ => sunrise_core::nbt::Compound::new(),
            };
            data.insert("working".into(), sunrise_core::nbt::Tag::Int(1));
            if event.hand == Hand::Off {
                data.insert("offhand".into(), sunrise_core::nbt::Tag::Int(1));
            }
            let mut next = event.stack.clone();
            let mut patch = sunrise_core::nbt::Compound::new();
            patch.insert(
                "minecraft:custom_data".into(),
                sunrise_core::nbt::Tag::Compound(data),
            );
            next.apply_components(&patch).unwrap();
            assert!(host.predict_set_inventory_slot(slot, Some(next)));
            if custom_int_api(event.stack, "full") != Some(1) {
                let staged = ItemStack::new("minecraft:gold_ingot", 1)
                    .try_into_api()
                    .unwrap();
                assert!(host.predict_set_inventory_slot(5, Some(staged)));
            }
            // Pass into start_mod_use so a held use starts with the updated stack.
            None
        }

        fn release_using(&self, host: HostSide<'_>, event: &mut mod_api::ReleaseUsingEvent<'_>) {
            let HostSide::Client(host) = host else {
                return;
            };
            self.releases.fetch_add(1, Ordering::SeqCst);
            let slot = if custom_int_api(event.stack, "offhand") == Some(1) {
                40
            } else {
                0
            };
            let released = tagged_stack(TOOL_ITEM, 1, "working", 0)
                .try_into_api()
                .unwrap();
            assert!(host.predict_set_inventory_slot(slot, Some(released)));
            // Write returned item into slot 6 if slot 6 is empty (full-inventory test fills it).
            if custom_int_api(event.stack, "full") != Some(1) {
                let returned = ItemStack::new("minecraft:diamond", 1)
                    .try_into_api()
                    .unwrap();
                assert!(host.predict_set_inventory_slot(6, Some(returned)));
            }
            event.used = true;
        }

        fn on_use_tick(&self, host: HostSide<'_>, event: &mut mod_api::OnUseTickEvent<'_>) {
            let HostSide::Client(host) = host else {
                return;
            };
            if custom_int_api(event.stack, "tick_predict") != Some(1) {
                return;
            }
            self.use_ticks.fetch_add(1, Ordering::SeqCst);
            if custom_int_api(event.stack, "server_sync") == Some(1) {
                self.saw_server_sync_in_tick.fetch_add(1, Ordering::SeqCst);
            }
            // Block writes stay closed during on_use_tick; only inventory slots open.
            let stone = host.block_state_id("minecraft:stone").unwrap();
            assert!(!host.predict_set_block(
                [0, 64, 0],
                stone,
                mod_api::BlockUpdateFlags::NEIGHBORS,
            ));
            let slot = if custom_int_api(event.stack, "offhand") == Some(1) {
                40
            } else {
                0
            };
            let mut data = match event
                .stack
                .components()
                .and_then(|c| c.as_nbt().get_str("minecraft:custom_data"))
            {
                Some(sunrise_core::nbt::Tag::Compound(existing)) => existing.clone(),
                _ => sunrise_core::nbt::Compound::new(),
            };
            data.insert(
                "tick_remaining".into(),
                sunrise_core::nbt::Tag::Int(event.remaining),
            );
            let mut updated = event.stack.clone();
            let mut patch = sunrise_core::nbt::Compound::new();
            patch.insert(
                "minecraft:custom_data".into(),
                sunrise_core::nbt::Tag::Compound(data),
            );
            updated.apply_components(&patch).unwrap();
            assert!(host.predict_set_inventory_slot(slot, Some(updated)));
            let progress = ItemStack::new("minecraft:lapis_lazuli", event.remaining as u32)
                .try_into_api()
                .unwrap();
            assert!(host.predict_set_inventory_slot(4, Some(progress)));
        }

        fn on_stop_using(&self, host: HostSide<'_>, event: &mut mod_api::OnStopUsingEvent<'_>) {
            let HostSide::Client(host) = host else {
                return;
            };
            self.stops.fetch_add(1, Ordering::SeqCst);
            if custom_int_api(event.stack, "clear_on_stop") == Some(1) {
                let cleared = tagged_stack(TOOL_ITEM, 1, "working", 0)
                    .try_into_api()
                    .unwrap();
                assert!(host.predict_set_inventory_slot(0, Some(cleared)));
            }
        }
    }

    fn with_tool_predict_client(
        name: &str,
        plugin: &ToolPredictMod,
        test: impl FnOnce(
            &mut sunrise_client_gameplay::game::ClientGame<'_>,
            &mut sunrise_client_gameplay::game::ClientTurn,
        ),
    ) {
        if sunrise_gameplay::game::native_entity_refs::tests::run_fresh_cases(
            name,
            "SUNRISE_ITEM_USE_SLOT_PREDICTION_CHILD",
            &["valid"],
        ) {
            return;
        }
        let mods: mod_api::Mods = vec![mod_api::ModEntry::new(
            "tool_predict",
            Box::new(plugin.clone()),
        )]
        .into();
        mod_platform::testing::with_mods(mods.clone(), || {
            sunrise_gameplay_common::game::api_values::install_parts(&mods).unwrap();
            mod_api::__private::mark_game_thread();
            let base = crate::prepared_test_root::prepared_root(&[]);
            let root =
                sunrise_gameplay_common::game::mods::content_root(&base, &Default::default())
                    .unwrap()
                    .prepared()
                    .to_owned();
            with_interaction_client_game_at(root, test);
        });
    }

    #[test]
    #[ignore = "daily"]
    fn predict_set_inventory_slot_works_in_air_use_and_immediate_release_for_both_hands() {
        use sunrise_protocol::packets::play::{BlockChangedAck, Clientbound, ContainerSetSlot};

        let plugin = ToolPredictMod::default();
        with_tool_predict_client(
            "cut_layout::game::remote::interaction_event_tests::use_item_hand_tests::item_use_slot_prediction_tests::predict_set_inventory_slot_works_in_air_use_and_immediate_release_for_both_hands",
            &plugin,
            |game, lp| {
                // Outside any block-use or item-use scope, slot prediction stays refused.
                assert!(!game.predict_set_inventory_slot(lp, 5, None));

                // Direct Consume answer from air ItemPart::use_item also predicts slots.
                lp.common.pl.inventory = vec![None; 36];
                lp.common.pl.offhand = None;
                lp.common.pl.selected = 0;
                lp.common.pl.inventory[0] = Some(ItemStack::new(INSTANT_ITEM, 1));
                assert!(game.remote_use_item(lp, Hand::Main));
                assert_eq!(
                    lp.common.pl.inventory[0].as_ref().map(|s| &*s.item),
                    Some("minecraft:copper_ingot")
                );

                for hand in [Hand::Main, Hand::Off] {
                    lp.common.pl.inventory = vec![None; 36];
                    lp.common.pl.offhand = None;
                    lp.common.pl.selected = 0;
                    lp.common.pl.using = None;
                    let slot = if hand == Hand::Off { 40usize } else { 0usize };
                    *game.common.stack_in_mut(&mut lp.common, slot) =
                        Some(ItemStack::new(TOOL_ITEM, 1));

                    // Air use: updates held component and slot 5 immediately, starts held use.
                    assert!(game.remote_use_item(lp, hand), "{hand:?}");
                    assert_eq!(
                        custom_int(game.common.stack_in(&lp.common, slot), "working"),
                        Some(1),
                        "{hand:?}"
                    );
                    assert_eq!(
                        lp.common.pl.inventory[5].as_ref().map(|s| &*s.item),
                        Some("minecraft:gold_ingot"),
                        "{hand:?}"
                    );
                    assert!(lp.common.pl.using.is_some(), "{hand:?}");
                    let synced = &game.client.remote.as_ref().unwrap().synced;
                    assert_eq!(synced[5], lp.common.pl.inventory[5], "no creative edit");

                    // Let go immediately after start: release_using updates held component and slot 6.
                    game.release_remote_use(lp);
                    assert_eq!(
                        custom_int(game.common.stack_in(&lp.common, slot), "working"),
                        Some(0),
                        "{hand:?}"
                    );
                    assert_eq!(
                        lp.common.pl.inventory[6].as_ref().map(|s| &*s.item),
                        Some("minecraft:diamond"),
                        "{hand:?}"
                    );

                    // Block acks do NOT undo predicted item-use slot writes.
                    let seq = game.client.remote.as_ref().unwrap().sequence;
                    game.handle_packet(
                        lp,
                        Clientbound::BlockChangedAck(BlockChangedAck { sequence: seq }),
                    )
                    .unwrap();
                    assert_eq!(
                        lp.common.pl.inventory[6].as_ref().map(|s| &*s.item),
                        Some("minecraft:diamond"),
                        "{hand:?}"
                    );

                    // Server slot sync (hotbar slot 6 = window 0 wire slot 42) replaces the prediction.
                    let server_item =
                        game.to_network(&Some(ItemStack::new("minecraft:iron_ingot", 3)));
                    game.handle_packet(
                        lp,
                        Clientbound::ContainerSetSlot(ContainerSetSlot {
                            container: 0,
                            state: 1,
                            slot: 42,
                            item: server_item,
                        }),
                    )
                    .unwrap();
                    assert_eq!(
                        lp.common.pl.inventory[6]
                            .as_ref()
                            .map(|s| (&*s.item, s.count)),
                        Some(("minecraft:iron_ingot", 3)),
                        "{hand:?}"
                    );
                }
                assert_eq!(plugin.releases.load(Ordering::SeqCst), 2);
            },
        );
    }

    #[test]
    #[ignore = "daily"]
    fn predict_set_inventory_slot_works_on_finished_use_and_full_inventory_release() {
        use sunrise_protocol::packets::play::{BlockChangedAck, Clientbound};

        let plugin = ToolPredictMod::default();
        with_tool_predict_client(
            "cut_layout::game::remote::interaction_event_tests::use_item_hand_tests::item_use_slot_prediction_tests::predict_set_inventory_slot_works_on_finished_use_and_full_inventory_release",
            &plugin,
            |game, lp| {
                // 1. Finished use on both main hand and offhand preserves held component + byproduct.
                for hand in [Hand::Main, Hand::Off] {
                    lp.common.pl.inventory = vec![None; 36];
                    lp.common.pl.offhand = None;
                    lp.common.pl.selected = 0;
                    lp.common.pl.using = None;
                    let slot = if hand == Hand::Off { 40usize } else { 0usize };
                    *game.common.stack_in_mut(&mut lp.common, slot) =
                        Some(ItemStack::new(TOOL_ITEM, 1));

                    assert!(game.remote_use_item(lp, hand), "{hand:?}");
                    game.remote_complete_using(lp);
                    assert_eq!(
                        custom_int(game.common.stack_in(&lp.common, slot), "finished"),
                        Some(1),
                        "{hand:?}"
                    );
                    assert_eq!(
                        lp.common.pl.inventory[7]
                            .as_ref()
                            .map(|s| (&*s.item, s.count)),
                        Some(("minecraft:emerald", 2)),
                        "{hand:?}"
                    );
                    let seq = game.client.remote.as_ref().unwrap().sequence;
                    game.handle_packet(
                        lp,
                        Clientbound::BlockChangedAck(BlockChangedAck { sequence: seq }),
                    )
                    .unwrap();
                    assert_eq!(
                        custom_int(game.common.stack_in(&lp.common, slot), "finished"),
                        Some(1),
                        "{hand:?}"
                    );
                }
                assert_eq!(plugin.finishes.load(Ordering::SeqCst), 2);

                // 1b. Survival count-1 consumable: hook writing back the exact used-up stack
                // survives without being cleared, while changing event.result overrides it.
                lp.common.pl.creative = false;
                lp.common.pl.inventory = vec![None; 36];
                lp.common.pl.offhand = None;
                lp.common.pl.selected = 0;
                let apple = ItemStack::new("minecraft:apple", 1);
                lp.common.pl.inventory[0] = Some(apple.clone());
                lp.common.pl.using = Some((0, 32));
                game.remote_complete_using(lp);
                assert_eq!(lp.common.pl.inventory[0].as_ref(), Some(&apple));

                let override_apple = tagged_stack("minecraft:apple", 1, "override_result", 1);
                lp.common.pl.inventory[0] = Some(override_apple);
                lp.common.pl.using = Some((0, 32));
                game.remote_complete_using(lp);
                assert_eq!(
                    lp.common.pl.inventory[0].as_ref().map(|s| &*s.item),
                    Some("minecraft:stick")
                );
                lp.common.pl.creative = true;

                // 2. Release while inventory is full updates held stack without corrupting other slots.
                lp.common.pl.inventory = (0..36)
                    .map(|_| Some(ItemStack::new("minecraft:cobblestone", 64)))
                    .collect();
                lp.common.pl.offhand = None;
                lp.common.pl.selected = 0;
                lp.common.pl.using = None;
                lp.common.pl.inventory[0] = Some(tagged_stack(TOOL_ITEM, 1, "full", 1));

                assert!(game.remote_use_item(lp, Hand::Main));
                assert_eq!(
                    custom_int(lp.common.pl.inventory[0].as_ref(), "working"),
                    Some(1)
                );
                game.release_remote_use(lp);
                assert_eq!(
                    custom_int(lp.common.pl.inventory[0].as_ref(), "working"),
                    Some(0)
                );
                for slot in 1..36 {
                    assert_eq!(
                        lp.common.pl.inventory[slot]
                            .as_ref()
                            .map(|s| (&*s.item, s.count)),
                        Some(("minecraft:cobblestone", 64)),
                        "slot {slot}"
                    );
                }
            },
        );
    }

    #[test]
    #[ignore = "daily"]
    fn hotbar_switch_while_using_stops_without_running_release_using() {
        let plugin = ToolPredictMod::default();
        with_tool_predict_client(
            "cut_layout::game::remote::interaction_event_tests::use_item_hand_tests::item_use_slot_prediction_tests::hotbar_switch_while_using_stops_without_running_release_using",
            &plugin,
            |game, lp| {
                // Case A: hotbar switch followed by remote_tick_using clears use without
                // release_using, while on_stop_using can still predict-clear slot 0.
                lp.common.pl.inventory = vec![None; 36];
                lp.common.pl.offhand = None;
                lp.common.pl.selected = 0;
                lp.common.pl.using = None;
                lp.common.pl.inventory[0] = Some(tagged_stack(TOOL_ITEM, 1, "clear_on_stop", 1));
                lp.common.pl.inventory[1] = Some(ItemStack::new("minecraft:apple", 1));

                assert!(game.remote_use_item(lp, Hand::Main));
                assert!(lp.common.pl.using.is_some());
                assert_eq!(
                    custom_int(lp.common.pl.inventory[0].as_ref(), "working"),
                    Some(1)
                );
                lp.common.pl.selected = 1;
                game.remote_tick_using(lp);
                assert!(lp.common.pl.using.is_none());
                assert_eq!(
                    custom_int(lp.common.pl.inventory[0].as_ref(), "working"),
                    Some(0)
                );
                assert_eq!(plugin.stops.load(Ordering::SeqCst), 1);
                game.release_remote_use(lp);
                assert_eq!(plugin.releases.load(Ordering::SeqCst), 0);
                assert!(lp.common.pl.inventory[6].is_none());

                // Case B: hotbar switch followed immediately by release_remote_use on the same tick
                // still does NOT run release_using (matching Java LivingEntity.releaseUsingItem),
                // and runs on_stop_using with slot prediction open.
                lp.common.pl.selected = 0;
                lp.common.pl.inventory[0] = Some(tagged_stack(TOOL_ITEM, 1, "clear_on_stop", 1));
                assert!(game.remote_use_item(lp, Hand::Main));
                assert!(lp.common.pl.using.is_some());
                assert_eq!(
                    custom_int(lp.common.pl.inventory[0].as_ref(), "working"),
                    Some(1)
                );
                lp.common.pl.selected = 1;
                game.release_remote_use(lp);
                assert!(lp.common.pl.using.is_none());
                assert_eq!(
                    custom_int(lp.common.pl.inventory[0].as_ref(), "working"),
                    Some(0)
                );
                assert_eq!(plugin.stops.load(Ordering::SeqCst), 2);
                assert_eq!(plugin.releases.load(Ordering::SeqCst), 0);
                assert!(lp.common.pl.inventory[6].is_none());

                // Case C: emptied active hand is not a stop (no release_using and no on_stop_using).
                lp.common.pl.selected = 0;
                lp.common.pl.inventory[0] = Some(tagged_stack(TOOL_ITEM, 1, "clear_on_stop", 1));
                assert!(game.remote_use_item(lp, Hand::Main));
                lp.common.pl.inventory[0] = None;
                game.release_remote_use(lp);
                assert!(lp.common.pl.using.is_none());
                assert_eq!(plugin.stops.load(Ordering::SeqCst), 2);
                assert_eq!(plugin.releases.load(Ordering::SeqCst), 0);
            },
        );
    }

    #[test]
    #[ignore = "daily"]
    fn predict_set_inventory_slot_works_in_on_use_tick_for_both_hands() {
        use sunrise_protocol::packets::play::{BlockChangedAck, Clientbound, ContainerSetSlot};

        let plugin = ToolPredictMod::default();
        with_tool_predict_client(
            "cut_layout::game::remote::interaction_event_tests::use_item_hand_tests::item_use_slot_prediction_tests::predict_set_inventory_slot_works_in_on_use_tick_for_both_hands",
            &plugin,
            |game, lp| {
                // 1. Mod item (held_until_released path): main hand and offhand, first tick,
                // server slot update in between, last tick (remaining=1), and past-zero silence.
                for hand in [Hand::Main, Hand::Off] {
                    lp.common.pl.inventory = vec![None; 36];
                    lp.common.pl.offhand = None;
                    lp.common.pl.selected = 0;
                    lp.common.pl.using = None;
                    let (slot, wire_slot) = if hand == Hand::Off {
                        (40usize, 45i16)
                    } else {
                        (0usize, 36i16)
                    };
                    *game.common.stack_in_mut(&mut lp.common, slot) =
                        Some(tagged_stack(TOOL_ITEM, 1, "tick_predict", 1));

                    assert!(game.remote_use_item(lp, hand), "{hand:?}");
                    assert!(lp.common.pl.using.is_some(), "{hand:?}");

                    // First tick (ticks=0, remaining=20): updates held stack and slot 4 immediately.
                    game.remote_tick_using(lp);
                    assert_eq!(
                        custom_int(game.common.stack_in(&lp.common, slot), "tick_remaining"),
                        Some(20),
                        "{hand:?} first tick"
                    );
                    assert_eq!(
                        lp.common.pl.inventory[4]
                            .as_ref()
                            .map(|s| (&*s.item, s.count)),
                        Some(("minecraft:lapis_lazuli", 20)),
                        "{hand:?} first tick slot 4"
                    );
                    let synced = &game.client.remote.as_ref().unwrap().synced;
                    assert_eq!(synced[4], lp.common.pl.inventory[4], "no creative edit");
                    // Scope closes right after remote_tick_using returns.
                    assert!(!game.predict_set_inventory_slot(lp, 4, None), "{hand:?}");

                    // Server slot update in between replaces both slot 4 and the held stack.
                    let mut synced_held = ItemStack::new(TOOL_ITEM, 1);
                    let mut synced_data = sunrise_core::nbt::Compound::new();
                    synced_data.insert("tick_predict".into(), sunrise_core::nbt::Tag::Int(1));
                    synced_data.insert("server_sync".into(), sunrise_core::nbt::Tag::Int(1));
                    if hand == Hand::Off {
                        synced_data.insert("offhand".into(), sunrise_core::nbt::Tag::Int(1));
                    }
                    synced_held.data_mut().set_other(
                        "minecraft:custom_data",
                        Some(sunrise_core::nbt::Tag::Compound(synced_data)),
                    );
                    let net_held = game.to_network(&Some(synced_held));
                    game.handle_packet(
                        lp,
                        Clientbound::ContainerSetSlot(ContainerSetSlot {
                            container: 0,
                            state: 1,
                            slot: wire_slot,
                            item: net_held,
                        }),
                    )
                    .unwrap();
                    let net_mid =
                        game.to_network(&Some(ItemStack::new("minecraft:redstone", 5)));
                    game.handle_packet(
                        lp,
                        Clientbound::ContainerSetSlot(ContainerSetSlot {
                            container: 0,
                            state: 2,
                            slot: 40,
                            item: net_mid,
                        }),
                    )
                    .unwrap();
                    assert_eq!(
                        lp.common.pl.inventory[4]
                            .as_ref()
                            .map(|s| (&*s.item, s.count)),
                        Some(("minecraft:redstone", 5)),
                        "{hand:?} server sync mid-use"
                    );

                    // Next tick (ticks=1, remaining=19) sees server_sync=1 and writes again.
                    game.remote_tick_using(lp);
                    assert_eq!(
                        custom_int(game.common.stack_in(&lp.common, slot), "server_sync"),
                        Some(1),
                        "{hand:?} kept server_sync"
                    );
                    assert_eq!(
                        custom_int(game.common.stack_in(&lp.common, slot), "tick_remaining"),
                        Some(19),
                        "{hand:?} tick 2"
                    );
                    assert_eq!(
                        lp.common.pl.inventory[4]
                            .as_ref()
                            .map(|s| (&*s.item, s.count)),
                        Some(("minecraft:lapis_lazuli", 19)),
                        "{hand:?} tick 2 slot 4"
                    );

                    // Advance through remaining ticks up to the last tick (ticks=19, remaining=1).
                    for _ in 2..20 {
                        game.remote_tick_using(lp);
                    }
                    assert_eq!(
                        custom_int(game.common.stack_in(&lp.common, slot), "tick_remaining"),
                        Some(1),
                        "{hand:?} last tick"
                    );
                    assert_eq!(
                        lp.common.pl.inventory[4]
                            .as_ref()
                            .map(|s| (&*s.item, s.count)),
                        Some(("minecraft:lapis_lazuli", 1)),
                        "{hand:?} last tick slot 4"
                    );
                    // Block acks do NOT undo predicted tick slot writes.
                    let seq = game.client.remote.as_ref().unwrap().sequence;
                    game.handle_packet(
                        lp,
                        Clientbound::BlockChangedAck(BlockChangedAck { sequence: seq }),
                    )
                    .unwrap();
                    assert_eq!(
                        custom_int(game.common.stack_in(&lp.common, slot), "tick_remaining"),
                        Some(1),
                        "{hand:?} survives block ack"
                    );

                    // Past-zero tick (ticks=20, remaining=0) does not re-fire on_use_tick.
                    let before_zero = plugin.use_ticks.load(Ordering::SeqCst);
                    game.remote_tick_using(lp);
                    assert_eq!(plugin.use_ticks.load(Ordering::SeqCst), before_zero);
                }
                assert_eq!(plugin.use_ticks.load(Ordering::SeqCst), 40);
                assert_eq!(plugin.saw_server_sync_in_tick.load(Ordering::SeqCst), 38);

                // 2. Consumable path (non-mod_use item): on_use_tick opens slot prediction too.
                lp.common.pl.creative = false;
                lp.common.pl.inventory = vec![None; 36];
                lp.common.pl.offhand = None;
                lp.common.pl.selected = 0;
                lp.common.pl.using = Some((0, 0));
                lp.common.pl.use_duration = 32;
                let apple = tagged_stack("minecraft:apple", 1, "tick_predict", 1);
                lp.common.pl.inventory[0] = Some(apple.clone());
                lp.common.pl.use_start.item = Some(apple);
                game.remote_tick_using(lp);
                assert_eq!(
                    custom_int(lp.common.pl.inventory[0].as_ref(), "tick_remaining"),
                    Some(32)
                );
                assert_eq!(
                    lp.common.pl.inventory[4]
                        .as_ref()
                        .map(|s| (&*s.item, s.count)),
                    Some(("minecraft:lapis_lazuli", 32))
                );
                assert!(!game.predict_set_inventory_slot(lp, 4, None));
            },
        );
    }
}
