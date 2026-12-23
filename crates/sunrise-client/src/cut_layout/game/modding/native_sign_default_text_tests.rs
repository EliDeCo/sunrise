//! A mod's `sign_default_text` answer and content-sign default fallback on missing/unreadable sides.
use super::native_entity_refs::tests::{run_fresh_cases, with_game_at};
use mod_api::{
    Block, BlockPart, BlocksEvent, Hooks, LevelSide, ModEntry, Mods, Registrar,
    RegistrationContext, SignDefaultText, SignDefaultTextEvent, SignSideDefault,
};
use std::cell::Cell;
use sunrise_gameplay_common::game::block_items::BlockItemsGameExt1 as _;
use sunrise_gameplay_common::game::chat_common::ChatCommonGameExt1 as _;
use sunrise_gameplay_common::game::native_hooks::SharedGameExt1 as _;
use sunrise_level::containers::BlockEntity;

const BOARD: &str = "sign_text:board";
const PLAIN: &str = "sign_text:plain";
const ORDINARY: &str = "sign_text:ordinary";
thread_local! {
    static MODE: Cell<u8> = const { Cell::new(0) };
    static CALLS: Cell<usize> = const { Cell::new(0) };
}

struct BoardPart;
#[mod_api::sunrise_part]
impl BlockPart for BoardPart {
    fn sign_default_text(
        &self,
        _: LevelSide<'_>,
        _: &mut SignDefaultTextEvent,
    ) -> Option<SignDefaultText> {
        CALLS.with(|calls| calls.set(calls.get() + 1));
        let mut front = SignSideDefault::new("red");
        front.glowing = true;
        front.lines = vec!["Welcome".into(), "to".into(), "Ruby".into()];
        let mut back = SignSideDefault::new("white");
        back.lines = vec!["Back".into()];
        match MODE.with(Cell::get) {
            0 => Some(SignDefaultText::new(front, back)),
            1 => Some(SignDefaultText::both(SignSideDefault::new("lime"))),
            _ => None,
        }
    }
}

struct SignTextMod;
#[mod_api::__subscriptions]
impl Hooks for SignTextMod {
    fn register(&self, r: &mut dyn Registrar, _: &RegistrationContext) {
        let board = r.block_key(BOARD);
        r.block_part(board, BoardPart);
    }

    fn blocks(&self, _: &RegistrationContext, event: &mut BlocksEvent<'_>) {
        for id in [BOARD, PLAIN] {
            let mut block = Block::new(id, "minecraft:oak_sign");
            block.sign_text_color = Some("light_blue".into());
            block.sign_text_glow = Some(true);
            event.register(block).unwrap();
        }
        event
            .register(Block::new(ORDINARY, "minecraft:oak_sign"))
            .unwrap();
    }
}

fn sign_of(entity: Option<BlockEntity>) -> sunrise_level::signs_data::SignData {
    match entity {
        Some(BlockEntity::Sign(sign)) => sign,
        entity => panic!("expected a sign, got {entity:?}"),
    }
}

#[test]
#[ignore = "daily"]
fn a_mod_chooses_a_new_content_signs_text() {
    if run_fresh_cases(
        "cut_layout::game::server_side::native_sign_default_text_tests::a_mod_chooses_a_new_content_signs_text",
        "SUNRISE_SIGN_DEFAULT_TEXT_CHILD",
        &["run"],
    ) {
        return;
    }
    let mods: Mods = vec![ModEntry::new("sign_text", Box::new(SignTextMod))].into();
    mod_platform::testing::with_mods(mods.clone(), || {
        sunrise_gameplay_common::game::api_values::install_parts(&mods).unwrap();
        mod_api::__private::mark_game_thread();
        let base = crate::prepared_test_root::prepared_root(&[]);
        let root =
            sunrise_gameplay_common::game::mods::content_root(&base, &Default::default()).unwrap();
        with_game_at(root.prepared().to_path_buf(), |game| {
            game.with_turn(|game, lp| {
                let registry = game.pack.assets.registry;
                let state = |name: &str| registry.default_state(name).unwrap();
                let (board, plain, ordinary, vanilla) = (
                    state(BOARD),
                    state(PLAIN),
                    state(ORDINARY),
                    state("minecraft:oak_sign"),
                );
                let text = |sign: &sunrise_level::signs_data::SignData| {
                    (
                        (
                            sign.front.color,
                            sign.front.glowing,
                            sign.front.lines.clone(),
                        ),
                        (sign.back.color, sign.back.glowing, sign.back.lines.clone()),
                    )
                };
                let line = |lines: &[&str]| {
                    let mut out: [String; 4] = Default::default();
                    for (slot, text) in out.iter_mut().zip(lines) {
                        *slot = (*text).to_owned();
                    }
                    out
                };

                // The answer replaces the declared light blue glow on both sides.
                let first = sign_of(game.new_block_entity_for_state(lp, board));
                assert_eq!(
                    text(&first),
                    (
                        (14, true, line(&["Welcome", "to", "Ruby"])),
                        (0, false, line(&["Back"]))
                    )
                );
                assert_eq!(CALLS.with(Cell::get), 1);

                // A later placement can be answered differently.
                MODE.with(|mode| mode.set(1));
                let second = sign_of(game.new_block_entity_for_state(lp, board));
                assert_eq!(
                    text(&second),
                    ((5, false, line(&[])), (5, false, line(&[])))
                );

                // No answer keeps the declared text; so does a sign with no part.
                MODE.with(|mode| mode.set(2));
                let declared = ((3, true, line(&[])), (3, true, line(&[])));
                let black = ((15, false, line(&[])), (15, false, line(&[])));
                assert_eq!(
                    text(&sign_of(game.new_block_entity_for_state(lp, board))),
                    declared
                );
                MODE.with(|mode| mode.set(0));
                let calls = CALLS.with(Cell::get);
                assert_eq!(
                    text(&sign_of(game.new_block_entity_for_state(lp, plain))),
                    declared
                );
                assert_eq!(
                    text(&sign_of(game.new_block_entity_for_state(lp, ordinary))),
                    black
                );

                // A vanilla sign is never asked.
                assert_eq!(
                    text(&sign_of(game.new_block_entity_for_state(lp, vanilla))),
                    black
                );
                assert_eq!(CALLS.with(Cell::get), calls);

                // A saved sign keeps its text on load; decoding asks no one.
                let mut saved = first.clone();
                saved.front.lines[0] = "Saved".into();
                let tag = sunrise_sim::save::block_entity_encode::encode(
                    (1, 64, 1),
                    &BlockEntity::Sign(saved.clone()),
                    BOARD,
                    &Default::default(),
                );
                let (_, loaded) =
                    sunrise_sim::save::decode_block_entity_for_block(&tag, BOARD).unwrap();
                assert_eq!(sign_of(Some(loaded)).front.lines, saved.front.lines);
                assert_eq!(CALLS.with(Cell::get), calls);

                // Chunk/structure decode (declared-only, never calls `sign_default_text`):
                // missing or unreadable sides take declared colour/glow on opting-in content signs,
                // while ordinary content signs and vanilla signs keep SignText.EMPTY (black, unlit).
                let side_compound = |msg: &str| {
                    sunrise_core::nbt::Tag::compound([(
                        "messages",
                        sunrise_core::nbt::Tag::List(vec![
                            sunrise_core::nbt::Tag::String(msg.into()),
                            sunrise_core::nbt::Tag::String("".into()),
                            sunrise_core::nbt::Tag::String("".into()),
                            sunrise_core::nbt::Tag::String("".into()),
                        ]),
                    )])
                };
                let front_only = sunrise_core::nbt::Tag::compound([
                    (
                        "id",
                        sunrise_core::nbt::Tag::String("minecraft:sign".into()),
                    ),
                    ("x", sunrise_core::nbt::Tag::Int(1)),
                    ("y", sunrise_core::nbt::Tag::Int(64)),
                    ("z", sunrise_core::nbt::Tag::Int(1)),
                    ("front_text", side_compound("Only front")),
                ]);
                let back_only = sunrise_core::nbt::Tag::compound([
                    (
                        "id",
                        sunrise_core::nbt::Tag::String("minecraft:sign".into()),
                    ),
                    ("x", sunrise_core::nbt::Tag::Int(1)),
                    ("y", sunrise_core::nbt::Tag::Int(64)),
                    ("z", sunrise_core::nbt::Tag::Int(1)),
                    ("back_text", side_compound("Only back")),
                ]);
                let (_, plain_front) =
                    sunrise_sim::save::decode_block_entity_for_block(&front_only, PLAIN).unwrap();
                assert_eq!(
                    text(&sign_of(Some(plain_front))),
                    ((15, false, line(&["Only front"])), (3, true, line(&[])))
                );
                let (_, plain_back) =
                    sunrise_sim::save::decode_block_entity_for_block(&back_only, PLAIN).unwrap();
                assert_eq!(
                    text(&sign_of(Some(plain_back))),
                    ((3, true, line(&[])), (15, false, line(&["Only back"])))
                );
                let (_, ord_front) =
                    sunrise_sim::save::decode_block_entity_for_block(&front_only, ORDINARY)
                        .unwrap();
                assert_eq!(
                    text(&sign_of(Some(ord_front))),
                    ((15, false, line(&["Only front"])), (15, false, line(&[])))
                );
                let (_, vanilla_front) = sunrise_sim::save::decode_block_entity_for_block(
                    &front_only,
                    "minecraft:oak_sign",
                )
                .unwrap();
                assert_eq!(
                    text(&sign_of(Some(vanilla_front))),
                    ((15, false, line(&["Only front"])), (15, false, line(&[])))
                );
                assert_eq!(CALLS.with(Cell::get), calls);

                // Worldgen structure promotion uses the block name for content signs too.
                let mut struct_nbt = sunrise_core::nbt::Compound::new();
                struct_nbt.insert("front_text".into(), side_compound("Struct"));
                let promoted = sunrise_sim::structure_blocks::promote(
                    &[([1, 64, 1], struct_nbt.clone()), ([2, 64, 1], struct_nbt)],
                    |pos| {
                        if pos[0] == 1 {
                            PLAIN
                        } else {
                            "minecraft:oak_sign"
                        }
                    },
                );
                assert_eq!(promoted.modelled.len(), 2);
                assert_eq!(
                    text(&sign_of(Some(promoted.modelled[0].1.clone()))),
                    ((15, false, line(&["Struct"])), (3, true, line(&[])))
                );
                assert_eq!(
                    text(&sign_of(Some(promoted.modelled[1].1.clone()))),
                    ((15, false, line(&["Struct"])), (15, false, line(&[])))
                );

                // Live level `/setblock` with partial or unreadable NBT consults `sign_default_text`
                // and declared defaults for opting-in content signs, never vanilla or ordinary signs.
                game.build_registries();
                game.set_allow_commands(true);
                lp.common.lv.world.chunks.insert(
                    (0, 0),
                    std::sync::Arc::new(sunrise_level::chunk::Chunk::empty(0, 0)),
                );
                assert!(game.run_command(lp, "forceload add 0 0 15 15"));
                assert!(game.run_command(lp, "fill 2 63 2 13 63 2 stone"));
                assert!(game.run_command(
                    lp,
                    r#"setblock 2 64 2 sign_text:plain{front_text:{messages:["Cmd","","",""]}}"#,
                ));
                assert_eq!(
                    text(&sign_of(
                        lp.common.lv.world.block_entities.get(&(2, 64, 2)).cloned()
                    )),
                    ((15, false, line(&["Cmd"])), (3, true, line(&[])))
                );
                assert!(game.run_command(
                    lp,
                    r#"setblock 3 64 2 sign_text:board{front_text:{messages:["Cmd","","",""]}}"#,
                ));
                assert_eq!(
                    text(&sign_of(
                        lp.common.lv.world.block_entities.get(&(3, 64, 2)).cloned()
                    )),
                    ((15, false, line(&["Cmd"])), (0, false, line(&["Back"])))
                );
                assert!(game.run_command(
                    lp,
                    r#"setblock 4 64 2 sign_text:board{back_text:{messages:["OnlyB","","",""]}}"#,
                ));
                assert_eq!(
                    text(&sign_of(
                        lp.common.lv.world.block_entities.get(&(4, 64, 2)).cloned()
                    )),
                    (
                        (14, true, line(&["Welcome", "to", "Ruby"])),
                        (15, false, line(&["OnlyB"]))
                    )
                );
                assert!(game.run_command(
                    lp,
                    r#"setblock 5 64 2 sign_text:board{front_text:{messages:"bad"}}"#,
                ));
                assert_eq!(
                    text(&sign_of(
                        lp.common.lv.world.block_entities.get(&(5, 64, 2)).cloned()
                    )),
                    (
                        (14, true, line(&["Welcome", "to", "Ruby"])),
                        (0, false, line(&["Back"]))
                    )
                );
                assert!(game.run_command(
                    lp,
                    r#"setblock 6 64 2 sign_text:ordinary{front_text:{messages:["Ord","","",""]}}"#,
                ));
                assert_eq!(
                    text(&sign_of(
                        lp.common.lv.world.block_entities.get(&(6, 64, 2)).cloned()
                    )),
                    ((15, false, line(&["Ord"])), (15, false, line(&[])))
                );
                assert!(game.run_command(
                    lp,
                    r#"setblock 7 64 2 minecraft:oak_sign{front_text:{messages:["Oak","","",""]}}"#,
                ));
                assert_eq!(
                    text(&sign_of(
                        lp.common.lv.world.block_entities.get(&(7, 64, 2)).cloned()
                    )),
                    ((15, false, line(&["Oak"])), (15, false, line(&[])))
                );

                // Placing from a sign item whose components remove a side (`!minecraft:sign_text_front`)
                // or whose `minecraft:block_entity_data` carries an unreadable side keeps content-sign
                // defaults (before `canonical()` turns unreadable sides black), while vanilla stays black.
                let mut bad_bed_item = sunrise_items::items::ItemStack::new(PLAIN, 1);
                bad_bed_item.data_mut().set_other(
                    "minecraft:block_entity_data",
                    Some(sunrise_core::nbt::Tag::compound([
                        (
                            "id",
                            sunrise_core::nbt::Tag::String("minecraft:sign".into()),
                        ),
                        (
                            "front_text",
                            sunrise_core::nbt::Tag::compound([(
                                "messages",
                                sunrise_core::nbt::Tag::String("bad".into()),
                            )]),
                        ),
                    ])),
                );
                assert!(game.run_command(lp, "setblock 8 64 2 sign_text:plain"));
                assert_eq!(
                    game.apply_placed_item_common(lp, [8, 64, 2], &bad_bed_item, true),
                    Some(true)
                );
                assert_eq!(
                    text(&sign_of(
                        lp.common.lv.world.block_entities.get(&(8, 64, 2)).cloned()
                    )),
                    declared
                );

                let mut removed_front_item = sunrise_items::items::ItemStack::new(BOARD, 1);
                removed_front_item.data_mut().set_other(
                    "!minecraft:sign_text_front",
                    Some(sunrise_core::nbt::Tag::Compound(Default::default())),
                );
                assert!(game.run_command(
                    lp,
                    r#"setblock 9 64 2 sign_text:board{front_text:{messages:["Old","","",""],color:"blue"},back_text:{messages:["Kept","","",""],color:"green"}}"#,
                ));
                assert_eq!(
                    game.apply_placed_item_common(lp, [9, 64, 2], &removed_front_item, true),
                    Some(false)
                );
                assert_eq!(
                    text(&sign_of(
                        lp.common.lv.world.block_entities.get(&(9, 64, 2)).cloned()
                    )),
                    (
                        (14, true, line(&["Welcome", "to", "Ruby"])),
                        (13, false, line(&["Kept"]))
                    )
                );

                let mut vanilla_removed =
                    sunrise_items::items::ItemStack::new("minecraft:oak_sign", 1);
                vanilla_removed.data_mut().set_other(
                    "!minecraft:sign_text_front",
                    Some(sunrise_core::nbt::Tag::Compound(Default::default())),
                );
                assert!(game.run_command(
                    lp,
                    r#"setblock 10 64 2 minecraft:oak_sign{front_text:{messages:["Old","","",""],color:"blue"},back_text:{messages:["Kept","","",""],color:"green"}}"#,
                ));
                assert_eq!(
                    game.apply_placed_item_common(lp, [10, 64, 2], &vanilla_removed, true),
                    Some(false)
                );
                assert_eq!(
                    text(&sign_of(
                        lp.common.lv.world.block_entities.get(&(10, 64, 2)).cloned()
                    )),
                    ((15, false, line(&[])), (13, false, line(&["Kept"])))
                );

                // Partial `block_entity_data` (e.g. `front_text:{color:"red"}` without `messages`)
                // merges over the placed sign's existing side into a readable side and must NOT be
                // discarded as unreadable.
                let mut partial_red_bed = sunrise_items::items::ItemStack::new(PLAIN, 1);
                partial_red_bed.data_mut().set_other(
                    "minecraft:block_entity_data",
                    Some(sunrise_core::nbt::Tag::compound([
                        (
                            "id",
                            sunrise_core::nbt::Tag::String("minecraft:sign".into()),
                        ),
                        (
                            "front_text",
                            sunrise_core::nbt::Tag::compound([(
                                "color",
                                sunrise_core::nbt::Tag::String("red".into()),
                            )]),
                        ),
                    ])),
                );
                assert!(game.run_command(lp, "setblock 11 64 2 sign_text:plain"));
                assert_eq!(
                    game.apply_placed_item_common(lp, [11, 64, 2], &partial_red_bed, true),
                    Some(true)
                );
                assert_eq!(
                    text(&sign_of(
                        lp.common.lv.world.block_entities.get(&(11, 64, 2)).cloned()
                    )),
                    ((14, true, line(&[])), (3, true, line(&[])))
                );

                let mut partial_blue_board = sunrise_items::items::ItemStack::new(BOARD, 1);
                partial_blue_board.data_mut().set_other(
                    "minecraft:block_entity_data",
                    Some(sunrise_core::nbt::Tag::compound([
                        (
                            "id",
                            sunrise_core::nbt::Tag::String("minecraft:sign".into()),
                        ),
                        (
                            "front_text",
                            sunrise_core::nbt::Tag::compound([(
                                "color",
                                sunrise_core::nbt::Tag::String("blue".into()),
                            )]),
                        ),
                    ])),
                );
                assert!(game.run_command(lp, "setblock 12 64 2 sign_text:board"));
                assert_eq!(
                    game.apply_placed_item_common(lp, [12, 64, 2], &partial_blue_board, true),
                    Some(true)
                );
                assert_eq!(
                    text(&sign_of(
                        lp.common.lv.world.block_entities.get(&(12, 64, 2)).cloned()
                    )),
                    (
                        (11, true, line(&["Welcome", "to", "Ruby"])),
                        (0, false, line(&["Back"]))
                    )
                );

                let mut vanilla_partial_red =
                    sunrise_items::items::ItemStack::new("minecraft:oak_sign", 1);
                vanilla_partial_red.data_mut().set_other(
                    "minecraft:block_entity_data",
                    Some(sunrise_core::nbt::Tag::compound([
                        (
                            "id",
                            sunrise_core::nbt::Tag::String("minecraft:sign".into()),
                        ),
                        (
                            "front_text",
                            sunrise_core::nbt::Tag::compound([(
                                "color",
                                sunrise_core::nbt::Tag::String("red".into()),
                            )]),
                        ),
                    ])),
                );
                assert!(game.run_command(lp, "setblock 13 64 2 minecraft:oak_sign"));
                assert_eq!(
                    game.apply_placed_item_common(lp, [13, 64, 2], &vanilla_partial_red, true),
                    Some(true)
                );
                assert_eq!(
                    text(&sign_of(
                        lp.common.lv.world.block_entities.get(&(13, 64, 2)).cloned()
                    )),
                    ((14, false, line(&[])), (15, false, line(&[])))
                );

                // Chunk decode -> encode -> decode round-trip with unreadable sides:
                // an opting-in content sign must keep its declared default across re-save instead
                // of reverting to black/unlit from a stale unreadable source, while vanilla signs
                // keep their untouched `SignData::decode` on first load and canonicalize to
                // `SignText.EMPTY` on re-save.
                let mut raw_chunk = sunrise_level::chunk::Chunk::empty(1, 0);
                raw_chunk.set(1, 64, 1, plain.0);
                raw_chunk.set(2, 64, 1, vanilla.0);
                let mut chunk_tag = sunrise_sim::save::encode(
                    &raw_chunk,
                    registry,
                    game.res.biomes(),
                    &Default::default(),
                );
                let unreadable_sign = |x: i32| {
                    sunrise_core::nbt::Tag::compound([
                        (
                            "id",
                            sunrise_core::nbt::Tag::String("minecraft:sign".into()),
                        ),
                        ("x", sunrise_core::nbt::Tag::Int(x)),
                        ("y", sunrise_core::nbt::Tag::Int(64)),
                        ("z", sunrise_core::nbt::Tag::Int(1)),
                        (
                            "front_text",
                            sunrise_core::nbt::Tag::compound([(
                                "messages",
                                sunrise_core::nbt::Tag::List(vec![
                                    sunrise_core::nbt::Tag::String("a".into()),
                                    sunrise_core::nbt::Tag::String("b".into()),
                                ]),
                            )]),
                        ),
                        (
                            "back_text",
                            sunrise_core::nbt::Tag::compound([(
                                "color",
                                sunrise_core::nbt::Tag::String("red".into()),
                            )]),
                        ),
                    ])
                };
                if let sunrise_core::nbt::Tag::Compound(root) = &mut chunk_tag.tag {
                    root.insert(
                        "block_entities".into(),
                        sunrise_core::nbt::Tag::List(vec![
                            unreadable_sign(17),
                            unreadable_sign(18),
                        ]),
                    );
                }
                let loaded_once =
                    sunrise_sim::save::decode(&chunk_tag, registry, game.res.biomes()).unwrap();
                let find_sign = |chunk: &sunrise_level::chunk::Chunk, pos: (i32, i32, i32)| {
                    chunk
                        .block_entities
                        .iter()
                        .find(|(p, _)| *p == pos)
                        .map(|(_, e)| sign_of(Some(e.clone())))
                        .unwrap()
                };
                assert_eq!(text(&find_sign(&loaded_once, (17, 64, 1))), declared);
                assert_eq!(
                    text(&find_sign(&loaded_once, (18, 64, 1))),
                    ((15, false, line(&["a", "b"])), (14, false, line(&[])))
                );
                let sources = &loaded_once.saved.as_ref().unwrap().block_entity_sources;
                let plain_source = sources
                    .iter()
                    .find(|(p, _)| *p == (17, 64, 1))
                    .map(|(_, t)| t)
                    .unwrap();
                assert!(plain_source.get("front_text").is_none());
                assert!(plain_source.get("back_text").is_none());
                let vanilla_source = sources
                    .iter()
                    .find(|(p, _)| *p == (18, 64, 1))
                    .map(|(_, t)| t)
                    .unwrap();
                assert!(vanilla_source.get("front_text").is_some());
                assert!(vanilla_source.get("back_text").is_some());
                let resaved = sunrise_sim::save::encode(
                    &loaded_once,
                    registry,
                    game.res.biomes(),
                    &Default::default(),
                );
                let loaded_twice =
                    sunrise_sim::save::decode(&resaved, registry, game.res.biomes()).unwrap();
                assert_eq!(text(&find_sign(&loaded_twice, (17, 64, 1))), declared);
                assert_eq!(text(&find_sign(&loaded_twice, (18, 64, 1))), black);
            });
        });
    });
}
