//! A mod's `sign_default_text` answer at the creation of a content sign's block entity.
use super::native_entity_refs::tests::{run_fresh_cases, with_game_at};
use mod_api::{
    Block, BlockPart, BlocksEvent, Hooks, LevelSide, ModEntry, Mods, Registrar,
    RegistrationContext, SignDefaultText, SignDefaultTextEvent, SignSideDefault,
};
use std::cell::Cell;
use sunrise_gameplay_common::game::native_hooks::SharedGameExt1 as _;
use sunrise_level::containers::BlockEntity;

const BOARD: &str = "sign_text:board";
const PLAIN: &str = "sign_text:plain";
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
                let (board, plain, vanilla) =
                    (state(BOARD), state(PLAIN), state("minecraft:oak_sign"));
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

                // A vanilla sign is never asked.
                assert_eq!(
                    text(&sign_of(game.new_block_entity_for_state(lp, vanilla))),
                    ((15, false, line(&[])), (15, false, line(&[])))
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

                // Decoding a sign with a missing side matches vanilla `SignBlockEntity.loadAdditional`:
                // missing sides decode as `SignText.EMPTY` (black, unlit) without asking the hook.
                let one_side = sunrise_core::nbt::Tag::compound([
                    (
                        "id",
                        sunrise_core::nbt::Tag::String("minecraft:sign".into()),
                    ),
                    ("x", sunrise_core::nbt::Tag::Int(1)),
                    ("y", sunrise_core::nbt::Tag::Int(64)),
                    ("z", sunrise_core::nbt::Tag::Int(1)),
                    (
                        "front_text",
                        sunrise_core::nbt::Tag::compound([(
                            "messages",
                            sunrise_core::nbt::Tag::List(vec![
                                sunrise_core::nbt::Tag::String("Only front".into()),
                                sunrise_core::nbt::Tag::String("".into()),
                                sunrise_core::nbt::Tag::String("".into()),
                                sunrise_core::nbt::Tag::String("".into()),
                            ]),
                        )]),
                    ),
                ]);
                let (_, partial_loaded) =
                    sunrise_sim::save::decode_block_entity_for_block(&one_side, BOARD).unwrap();
                assert_eq!(
                    text(&sign_of(Some(partial_loaded))),
                    ((15, false, line(&["Only front"])), (15, false, line(&[])))
                );
                assert_eq!(CALLS.with(Cell::get), calls);
            });
        });
    });
}
