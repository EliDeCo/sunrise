use super::loaded_arrow_shot_tests::with_game;
use std::collections::HashSet;
use sunrise_core::{geometry::Direction, nbt::Tag};
use sunrise_gameplay::game::{ServerGame, server_side::ServerTurn};
use sunrise_gameplay_common::game::commands_common::Target;
use sunrise_items::items::ItemStack;
use sunrise_sim::projectiles::{Projectile, ProjectileKind};
use sunrise_sim::store::key::EntityKey;

fn with_darts(test: &str, body: impl FnOnce(&mut ServerGame<'_>, &mut ServerTurn)) {
    sunrise_gameplay_common::game::in_own_process(
        &format!("cut_layout::game::creatures::mod_arrow_tests::{test}"),
        || {
            with_game(|game| {
                sunrise_gameplay_common::game::api_values::install_parts(&[]).unwrap();
                mod_api::__private::resolve_entity_types(
                    mod_api::__private::entity_types::VANILLA_NAMES
                        .iter()
                        .copied()
                        .chain(["ruby:dart"]),
                    |_| None,
                )
                .unwrap();
                assert!(sunrise_sim::projectiles::register_arrow_types([(
                    "ruby:dart".into(),
                    "ruby:shaft".into(),
                    3.5,
                )]));
                sunrise_sim::projectiles::bind_arrow_type_keys(
                    mod_api::__private::resolved_entity_type_key,
                )
                .unwrap();
                game.with_turn(body);
            });
        },
    );
}

fn entity(lp: &ServerTurn, uuid: [i32; 4]) -> EntityKey {
    lp.common
        .lv
        .store
        .by_uuid(sunrise_sim::lan::playerdata::ints_uuid(uuid))
        .and_then(|occupant| occupant.entity_key())
        .unwrap()
}

fn doubles(values: [f64; 3]) -> Tag {
    Tag::List(
        values
            .into_iter()
            .map(|v| Tag::Double(v.to_bits()))
            .collect(),
    )
}

fn dart(position: [f64; 3], velocity: [f64; 3], uuid: [i32; 4], extra: [(&str, Tag); 1]) -> Tag {
    Tag::compound(
        [
            ("id", Tag::String("ruby:dart".into())),
            ("Pos", doubles(position)),
            ("Motion", doubles(velocity)),
            ("UUID", Tag::IntArray(uuid.to_vec())),
            ("NoGravity", Tag::Byte(1)),
        ]
        .into_iter()
        .chain(extra),
    )
}

#[test]
#[ignore = "daily"]
fn each_loaded_mod_arrow_keeps_its_own_compound_by_its_entity_id() {
    with_darts(
        "each_loaded_mod_arrow_keeps_its_own_compound_by_its_entity_id",
        |game, lp| {
            let data = |n| Tag::compound([("which", Tag::Byte(n))]);
            let keys = HashSet::from([(0, 0)]);
            let record = |n, velocity| {
                dart(
                    [6.5, 201.5, 2.5],
                    [velocity, 0.0, 0.0],
                    [114, 0, 0, n],
                    [("data", data(n as i8))],
                )
            };
            lp.common
                .lv
                .world
                .queue_entity_nbt((0, 0), vec![record(1, 0.5), record(2, 0.0)]);
            game.spawn_loaded_entities(lp);
            let darts = [1, 2].map(|n| (entity(lp, [114, 0, 0, n]), data(n as i8)));
            let check = |game: &mut ServerGame<'_>, lp: &mut ServerTurn| {
                for (key, expected) in &darts {
                    let id = lp.common.lv.store.base(*key).unwrap().id.get();
                    let (_, saved) = game.save_projectile(lp, *key, &keys).unwrap();
                    assert_eq!(saved.get("id"), Some(&Tag::String("ruby:dart".into())));
                    assert_eq!(saved.get("data"), Some(expected));
                    let command = game
                        .entity_nbt_in_level(lp, Target::Projectile(id))
                        .unwrap();
                    assert_eq!(command.get("data"), Some(expected));
                }
            };
            check(game, lp);
            game.tick_projectiles(lp).unwrap();
            assert!(lp.common.lv.store.base(darts[0].0).unwrap().position().x > 6.5);
            check(game, lp);
        },
    );
}

#[test]
#[ignore = "daily"]
fn a_mod_arrow_carrying_a_spectral_arrow_item_hits_without_glowing() {
    with_darts(
        "a_mod_arrow_carrying_a_spectral_arrow_item_hits_without_glowing",
        |game, lp| {
            let uuid = [114, 0, 0, 10];
            let item = Tag::compound([
                ("id", Tag::String("minecraft:spectral_arrow".into())),
                ("count", Tag::Int(1)),
            ]);
            let tag = dart([11.5, 200.5, 2.5], [2.0, 0.0, 0.0], uuid, [("item", item)]);
            lp.common.lv.world.queue_entity_nbt((0, 0), vec![tag]);
            game.spawn_loaded_entities(lp);
            let arrow = lp
                .common
                .lv
                .bodies
                .projectiles
                .get(entity(lp, uuid))
                .unwrap();
            assert_eq!(
                &*arrow.arrow.as_ref().unwrap().pickup_item.item,
                "minecraft:spectral_arrow"
            );
            game.tick_projectiles(lp).unwrap();
            let pig_key = entity(lp, [114, 0, 0, 99]);
            let pig = lp.common.lv.bodies.mobs.get(pig_key).unwrap();
            assert_eq!(
                sunrise_sim::mobs::mob_synced_ref(&lp.common.lv.store, pig_key)
                    .unwrap()
                    .health(),
                3.0
            );
            assert!(!pig.is_currently_glowing());
        },
    );
}

fn dart_key() -> mod_api::EntityTypeKey {
    mod_api::__private::resolved_entity_type_key("ruby:dart").unwrap()
}

/// Every projectile in the level with the entity type its base carries.
fn projectiles(lp: &ServerTurn) -> Vec<(mod_api::EntityTypeKey, &Projectile)> {
    lp.common
        .lv
        .bodies
        .projectiles
        .iter()
        .map(|(key, p)| (lp.common.lv.store.base(key).unwrap().kind, p))
        .collect()
}

/// `count` projectiles, each a `ruby:dart` by its base, its own type and its content damage.
fn assert_darts(lp: &ServerTurn, count: usize) {
    let shots = projectiles(lp);
    assert_eq!(shots.len(), count);
    for (base_kind, p) in shots {
        assert_eq!(base_kind, dart_key());
        assert_eq!((p.entity_type(), p.type_key()), ("ruby:dart", dart_key()));
        assert!(matches!(
            p.kind,
            ProjectileKind::Arrow {
                base_damage: 3.5,
                ..
            }
        ));
    }
}

/// A data pack that lists the mod's ammo in `#minecraft:arrows`, as a bow only draws what the tag lists.
fn list_the_shaft_as_an_arrow(game: &mut ServerGame<'_>, lp: &mut ServerTurn) {
    let dir = std::env::temp_dir().join(format!("sunrise-mod-arrow-tag-{}", std::process::id()));
    let _ = std::fs::remove_dir_all(&dir);
    let tags = dir.join("datapacks/arrows/data/minecraft/tags/item");
    std::fs::create_dir_all(&tags).unwrap();
    std::fs::write(
        dir.join("datapacks/arrows/pack.mcmeta"),
        r#"{"pack":{"description":"fixture"}}"#,
    )
    .unwrap();
    std::fs::write(tags.join("arrows.json"), r#"{"values":["ruby:shaft"]}"#).unwrap();
    std::fs::write(
        dir.join("datapacks.json"),
        r#"{"enabled":["file/arrows"],"disabled":[]}"#,
    )
    .unwrap();
    game.server.session.install_fixture_root(dir);
    let stack = game.reload_datapacks(lp, false, &[]).unwrap();
    let root = game.options.resources.clone();
    game.server.world_tables.0 = game
        .stage_world_tables(lp, &stack, false, &root)
        .unwrap()
        .tables;
}

#[test]
#[ignore = "daily"]
fn a_player_bow_volley_shoots_content_arrows_with_the_content_damage() {
    with_darts(
        "a_player_bow_volley_shoots_content_arrows_with_the_content_damage",
        |game, lp| {
            list_the_shaft_as_an_arrow(game, lp);
            lp.common.pl.creative = false;
            game.previous_position = lp.common.pl.player.as_ref().expect("a player").position;
            let mut bow = ItemStack::new("minecraft:bow", 1);
            bow.enchant("minecraft:multishot", 1);
            *game.held_mut(&mut lp.common) = Some(bow.clone());
            lp.common.pl.inventory[9] = Some(ItemStack::new("ruby:shaft", 4));
            game.release_bow(lp, &bow, 20);
            assert_darts(lp, 3);
            assert_eq!(lp.common.pl.inventory[9].as_ref().map(|s| s.count), Some(3));
        },
    );
}

#[test]
#[ignore = "daily"]
fn a_player_crossbow_shoots_content_arrows_with_the_content_damage() {
    with_darts(
        "a_player_crossbow_shoots_content_arrows_with_the_content_damage",
        |game, lp| {
            game.previous_position = lp.common.pl.player.as_ref().expect("a player").position;
            let mut crossbow = ItemStack::new("minecraft:crossbow", 1);
            crossbow.data_mut().charged = vec![ItemStack::new("ruby:shaft", 1); 2];
            *game.held_mut(&mut lp.common) = Some(crossbow);
            game.shoot_crossbow(lp);
            assert_darts(lp, 2);
        },
    );
}

#[test]
#[ignore = "daily"]
fn a_dispenser_shoots_a_content_arrow_as_the_content_arrow() {
    with_darts(
        "a_dispenser_shoots_a_content_arrow_as_the_content_arrow",
        |game, lp| {
            game.dispense_item(
                lp,
                (5, 201, 5),
                Direction::East,
                ItemStack::new("ruby:shaft", 1),
            )
            .unwrap();
            assert_darts(lp, 1);
        },
    );
}

#[test]
#[ignore = "daily"]
fn data_and_the_type_selector_see_a_content_arrow_as_its_own_type() {
    with_darts(
        "data_and_the_type_selector_see_a_content_arrow_as_its_own_type",
        |game, lp| {
            let uuid = [114, 0, 0, 20];
            let tag = dart(
                [6.5, 201.5, 2.5],
                [0.0; 3],
                uuid,
                [("damage", Tag::Double(1.5f64.to_bits()))],
            );
            lp.common.lv.world.queue_entity_nbt((0, 0), vec![tag]);
            game.spawn_loaded_entities(lp);
            let key = entity(lp, uuid);
            assert!(game.run_command(
                lp,
                "data merge entity 00000072-0000-0000-0000-000000000014 {damage:9.0d}"
            ));
            let arrow = lp.common.lv.bodies.projectiles.get(key).unwrap();
            assert_eq!(
                (arrow.entity_type(), arrow.type_key()),
                ("ruby:dart", dart_key())
            );
            assert!(matches!(
                arrow.kind,
                ProjectileKind::Arrow {
                    base_damage: 9.0,
                    ..
                }
            ));
            assert_eq!(lp.common.lv.store.base(key).unwrap().kind, dart_key());
            assert!(game.run_command(lp, "execute if entity @e[type=ruby:dart]"));
            assert!(!game.run_command(lp, "execute if entity @e[type=minecraft:arrow]"));
        },
    );
}
