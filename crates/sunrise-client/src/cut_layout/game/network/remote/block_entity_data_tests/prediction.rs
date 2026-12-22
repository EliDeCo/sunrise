use super::*;

fn count_data(count: i32) -> sunrise_core::nbt::Compound {
    [("count".into(), Tag::Int(count))].into()
}

macro_rules! mod_nbt {
    ($lp:expr) => {
        match $lp.common.lv.world.block_entities.get(&(1, 64, 1)) {
            Some(sunrise_level::containers::BlockEntity::Mod(m)) => m.nbt.clone(),
            _ => panic!("the cell holds no mod block entity"),
        }
    };
}

/// A counter entity at (1, 64, 1) holding `{count: 3, name: "a"}`, with no use open.
macro_rules! with_predicted_counter {
    ($seen:ident, |$game:ident, $lp:ident| $body:block) => {{
        let $seen: Seen = Arc::new(Mutex::new(Vec::new()));
        let mods: mod_api::Mods = vec![mod_api::ModEntry::new(
            "notice",
            Box::new(TestMod($seen.clone())),
        )]
        .into();
        mod_platform::testing::with_mods(mods.clone(), || {
            sunrise_gameplay_common::game::api_values::install_parts(&mods).unwrap();
            sunrise_game_data::block_entity_types::install(
                sunrise_game_data::block_entity_types::BlockEntityTypes::new(
                    [("minecraft:stone".into(), "notice:counter".into())].into(),
                    vec!["notice:counter".into(), "notice:silent".into()],
                    ["notice:counter".into(), "notice:silent".into()],
                ),
            )
            .unwrap();
            with_client_game(|$game| {
                $game.with_here(|$game, $lp| {
                    let (pipe, _server) = sunrise_protocol::connection::Pipe::pair();
                    $game.connect_local($lp, pipe, "Predicted").unwrap();
                    let remote = $game.client.remote.as_mut().unwrap();
                    remote.logged_in = true;
                    Arc::make_mut(&mut remote.builtin).registries.insert(
                        "minecraft:block_entity_type".into(),
                        sunrise_protocol::registry::Ids::from_names(vec![
                            "notice:counter".into(),
                            "notice:silent".into(),
                        ]),
                    );
                    let stone = $game
                        .pack
                        .assets
                        .registry
                        .default_state("minecraft:stone")
                        .unwrap();
                    $lp.common
                        .lv
                        .world
                        .chunks
                        .insert((0, 0), Arc::new(sunrise_level::chunk::Chunk::empty(0, 0)));
                    $lp.common.lv.world.set(1, 64, 1, stone).unwrap();
                    $game.sync_block_entity($lp, (1, 64, 1), None, stone);
                    let initial: sunrise_core::nbt::Compound = [
                        ("count".into(), Tag::Int(3)),
                        ("name".into(), Tag::String("a".into())),
                    ]
                    .into();
                    $game.remote_block_entity_data(
                        $lp,
                        [1, 64, 1],
                        0,
                        mod_api::BlockEntityDataSource::UpdatePacket,
                        &Tag::Compound(initial),
                    );
                    $seen.lock().unwrap().clear();
                    $body
                });
            });
        });
    }};
}

#[test]
#[ignore = "daily"]
fn predicted_entity_data_shows_at_once_on_the_same_entity() {
    if run_fresh_cases(
        "cut_layout::game::remote::block_entity_data_tests::prediction::predicted_entity_data_shows_at_once_on_the_same_entity",
        "SUNRISE_BE_DATA_SHOWN_CHILD",
        &["shown"],
    ) {
        return;
    }
    with_predicted_counter!(seen, |game, lp| {
        let key = (1, 64, 1);
        let identity = lp.common.lv.world.block_entities.generation(&key);
        game.with_use_prediction(lp, 1, [0, 64, 0], |game, lp| {
            assert!(game.predict_set_block_entity_data(lp, [1, 64, 1], &count_data(5)));
            assert_eq!(mod_nbt!(lp).get_str("count"), Some(&Tag::Int(5)));
            assert!(seen.lock().unwrap().is_empty());
        });
        assert_eq!(lp.common.lv.world.block_entities.generation(&key), identity);
    });
}

#[test]
#[ignore = "daily"]
fn server_data_in_a_prediction_merges_at_once_and_stays_after_the_accepted_ack() {
    if run_fresh_cases(
        "cut_layout::game::remote::block_entity_data_tests::prediction::server_data_in_a_prediction_merges_at_once_and_stays_after_the_accepted_ack",
        "SUNRISE_BE_DATA_ACCEPTED_CHILD",
        &["accepted"],
    ) {
        return;
    }
    with_predicted_counter!(seen, |game, lp| {
        use mod_api::BlockEntityDataSource::UpdatePacket;
        use sunrise_protocol::packets::play::{BlockChangedAck, Clientbound};
        let key = (1, 64, 1);
        let identity = lp.common.lv.world.block_entities.generation(&key);
        game.with_use_prediction(lp, 1, [0, 64, 0], |game, lp| {
            assert!(game.predict_set_block_entity_data(lp, [1, 64, 1], &count_data(5)));
            game.remote_block_entity_data(
                lp,
                [1, 64, 1],
                0,
                UpdatePacket,
                &Tag::Compound(count_data(9)),
            );
            assert_eq!(mod_nbt!(lp).get_str("count"), Some(&Tag::Int(9)));
            assert_eq!(seen.lock().unwrap().len(), 1, "the packet notifies at once");
        });
        game.handle_packet(
            lp,
            Clientbound::BlockChangedAck(BlockChangedAck { sequence: 1 }),
        )
        .unwrap();
        let nbt = mod_nbt!(lp);
        assert_eq!(nbt.get_str("count"), Some(&Tag::Int(9)));
        assert_eq!(nbt.get_str("name"), None);
        assert_eq!(lp.common.lv.world.block_entities.generation(&key), identity);
        assert_eq!(seen.lock().unwrap().len(), 1, "the ack adds no notice");
    });
}

#[test]
#[ignore = "daily"]
fn predicted_entity_data_survives_an_ack_without_a_server_update() {
    if run_fresh_cases(
        "cut_layout::game::remote::block_entity_data_tests::prediction::predicted_entity_data_survives_an_ack_without_a_server_update",
        "SUNRISE_BE_DATA_STAYS_CHILD",
        &["stays"],
    ) {
        return;
    }
    with_predicted_counter!(seen, |game, lp| {
        use sunrise_protocol::packets::play::{BlockChangedAck, Clientbound};
        let key = (1, 64, 1);
        let identity = lp.common.lv.world.block_entities.generation(&key);
        game.with_use_prediction(lp, 1, [0, 64, 0], |game, lp| {
            assert!(game.predict_set_block_entity_data(lp, [1, 64, 1], &count_data(5)));
        });
        assert_eq!(mod_nbt!(lp).get_str("count"), Some(&Tag::Int(5)));
        // No server data came, and the ack settles the use: the predicted write stays.
        game.handle_packet(
            lp,
            Clientbound::BlockChangedAck(BlockChangedAck { sequence: 1 }),
        )
        .unwrap();
        let nbt = mod_nbt!(lp);
        assert_eq!(nbt.get_str("count"), Some(&Tag::Int(5)));
        assert_eq!(nbt.get_str("name"), None);
        assert_eq!(lp.common.lv.world.block_entities.generation(&key), identity);
        assert!(seen.lock().unwrap().is_empty());
    });
}

#[test]
#[ignore = "daily"]
fn overlapping_uses_keep_the_newest_write_through_both_acks() {
    if run_fresh_cases(
        "cut_layout::game::remote::block_entity_data_tests::prediction::overlapping_uses_keep_the_newest_write_through_both_acks",
        "SUNRISE_BE_DATA_OVERLAP_CHILD",
        &["overlap"],
    ) {
        return;
    }
    with_predicted_counter!(seen, |game, lp| {
        use sunrise_protocol::packets::play::{BlockChangedAck, Clientbound};
        let key = (1, 64, 1);
        let identity = lp.common.lv.world.block_entities.generation(&key);
        game.with_use_prediction(lp, 1, [0, 64, 0], |game, lp| {
            assert!(game.predict_set_block_entity_data(lp, [1, 64, 1], &count_data(5)));
        });
        game.with_use_prediction(lp, 2, [0, 64, 0], |game, lp| {
            assert!(game.predict_set_block_entity_data(lp, [1, 64, 1], &count_data(7)));
        });
        assert_eq!(mod_nbt!(lp).get_str("count"), Some(&Tag::Int(7)));
        game.handle_packet(
            lp,
            Clientbound::BlockChangedAck(BlockChangedAck { sequence: 1 }),
        )
        .unwrap();
        assert_eq!(mod_nbt!(lp).get_str("count"), Some(&Tag::Int(7)));
        game.handle_packet(
            lp,
            Clientbound::BlockChangedAck(BlockChangedAck { sequence: 2 }),
        )
        .unwrap();
        assert_eq!(mod_nbt!(lp).get_str("count"), Some(&Tag::Int(7)));
        assert_eq!(mod_nbt!(lp).get_str("name"), None);
        assert_eq!(lp.common.lv.world.block_entities.generation(&key), identity);
        assert!(seen.lock().unwrap().is_empty());
    });
}

#[test]
#[ignore = "daily"]
fn several_packets_in_one_prediction_merge_in_order_at_once_and_stay_after_the_ack() {
    if run_fresh_cases(
        "cut_layout::game::remote::block_entity_data_tests::prediction::several_packets_in_one_prediction_merge_in_order_at_once_and_stay_after_the_ack",
        "SUNRISE_BE_DATA_PACKETS_CHILD",
        &["packets"],
    ) {
        return;
    }
    with_predicted_counter!(seen, |game, lp| {
        use mod_api::BlockEntityDataSource::UpdatePacket;
        use sunrise_protocol::packets::play::{BlockChangedAck, Clientbound};
        game.with_use_prediction(lp, 1, [0, 64, 0], |game, lp| {
            assert!(game.predict_set_block_entity_data(lp, [1, 64, 1], &count_data(5)));
            assert!(game.predict_set_block_entity_data(lp, [1, 64, 1], &count_data(6)));
            assert_eq!(mod_nbt!(lp).get_str("count"), Some(&Tag::Int(6)));
            game.remote_block_entity_data(
                lp,
                [1, 64, 1],
                0,
                UpdatePacket,
                &Tag::Compound(count_data(9)),
            );
            game.remote_block_entity_data(
                lp,
                [1, 64, 1],
                0,
                UpdatePacket,
                &Tag::Compound(count_data(11)),
            );
            assert_eq!(mod_nbt!(lp).get_str("count"), Some(&Tag::Int(11)));
        });
        game.handle_packet(
            lp,
            Clientbound::BlockChangedAck(BlockChangedAck { sequence: 1 }),
        )
        .unwrap();
        let nbt = mod_nbt!(lp);
        assert_eq!(nbt.get_str("count"), Some(&Tag::Int(11)));
        assert_eq!(nbt.get_str("name"), None);
        let counts: Vec<Option<Tag>> = seen
            .lock()
            .unwrap()
            .iter()
            .map(|record| record.3.get_str("count").cloned())
            .collect();
        assert_eq!(
            counts,
            vec![Some(Tag::Int(9)), Some(Tag::Int(11)),],
            "each server packet notifies once in order"
        );
    });
}

#[test]
#[ignore = "daily"]
fn entity_data_is_refused_outside_a_use_and_at_unloaded_absent_or_vanilla_cells() {
    if run_fresh_cases(
        "cut_layout::game::remote::block_entity_data_tests::prediction::entity_data_is_refused_outside_a_use_and_at_unloaded_absent_or_vanilla_cells",
        "SUNRISE_BE_DATA_REFUSED_CHILD",
        &["refused"],
    ) {
        return;
    }
    with_predicted_counter!(seen, |game, lp| {
        let before = mod_nbt!(lp);
        let stone = game
            .pack
            .assets
            .registry
            .default_state("minecraft:stone")
            .unwrap();
        let chest = game
            .pack
            .assets
            .registry
            .default_state("minecraft:chest")
            .unwrap();
        // A loaded cell with no block entity.
        lp.common.lv.world.set(5, 64, 5, stone).unwrap();
        // A vanilla chest entity: not a mod entity.
        lp.common.lv.world.set(4, 64, 4, chest).unwrap();
        let vanilla = Tag::Compound(
            [
                ("id".into(), Tag::String("minecraft:chest".into())),
                ("x".into(), Tag::Int(4)),
                ("y".into(), Tag::Int(64)),
                ("z".into(), Tag::Int(4)),
            ]
            .into(),
        );
        let (_, entity) = sunrise_sim::save::decode_block_entity(&vanilla).unwrap();
        lp.common.lv.world.block_entities.insert((4, 64, 4), entity);

        assert!(
            !game.predict_set_block_entity_data(lp, [1, 64, 1], &count_data(5)),
            "outside a use"
        );
        assert_eq!(mod_nbt!(lp), before);
        game.with_use_prediction(lp, 1, [0, 64, 0], |game, lp| {
            assert!(
                !game.predict_set_block_entity_data(lp, [100, 64, 100], &count_data(5)),
                "unloaded"
            );
            assert!(
                !game.predict_set_block_entity_data(lp, [5, 64, 5], &count_data(5)),
                "absent"
            );
            assert!(
                !game.predict_set_block_entity_data(lp, [4, 64, 4], &count_data(5)),
                "vanilla"
            );
        });
        assert_eq!(mod_nbt!(lp), before);
        assert_eq!(
            seen.lock().unwrap().len(),
            0,
            "refused writes notify nothing"
        );
    });
}
