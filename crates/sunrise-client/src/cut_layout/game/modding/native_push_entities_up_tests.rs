//! `LevelWriteHost::push_entities_up` (`Block.pushEntitiesUp`): a block part that turns a short
//! block into a full one in `random_tick` calls it right before `set_block`, and what stands on
//! the block (the player, a pig, a pig riding a boat) ends on top of the new block without
//! leaving its vehicle. Through a transaction, the push runs at the commit and not after an abort.
use mod_api::{
    BlockPart, BlockUpdateFlags, EntityRef, Flow, Hooks, LevelWriteHost, RandomTickEvent, Registrar,
};
use std::sync::{Arc, mpsc::Receiver};
use sunrise_core::{
    geometry::Vec3,
    nbt::{Compound, Tag},
    position::BlockPos,
};
use sunrise_gameplay_common::game::{
    Dim, GameGameExt1, LevelDimension,
    native_entity_refs_common::NativeEntityRefsCommonGameExt1 as _,
};
use sunrise_protocol::{
    buf::Reader,
    packets::play::{Clientbound, relative},
};
use sunrise_sim::{
    lan::Out,
    motion::PlayerMotion,
    store::{key::EntityKey, occupant::ServerOccupant},
};
use sunrise_world::level::LevelEvent;

/// Soul sand's collision shape is 14/16 high, so a body stands at y 64.875 on one at y 64.
const SAND_TOP: f64 = 64.875;
/// Where a full block at y 64 puts what stood on it.
const FULL_TOP: f64 = 65.0;
const POS: [i32; 3] = [0, 64, 0];

/// A part whose random tick makes its block a full one, the way a farmland-like soil
/// does: it asks for the push first and writes the block after.
struct Grow {
    /// Writes the short block back in the same hook, before the queued push runs.
    back: bool,
}

#[mod_api::sunrise_part]
impl BlockPart for Grow {
    fn random_tick(&self, level: &mut dyn LevelWriteHost, event: &mut RandomTickEvent) -> Flow {
        let pos = [event.pos.x, event.pos.y, event.pos.z];
        let old = level.block_state(pos).unwrap();
        let stone = level.block_state_id("minecraft:stone").unwrap();
        assert!(level.push_entities_up(pos, old, stone));
        assert!(level.set_block(pos, stone, BlockUpdateFlags::CLIENTS));
        if self.back {
            assert!(level.set_block(pos, old, BlockUpdateFlags::CLIENTS));
        }
        Flow::Continue
    }
}

struct GrowMod;

#[mod_api::__subscriptions]
impl Hooks for GrowMod {
    fn register(&self, r: &mut dyn Registrar, _: &mod_api::RegistrationContext) {
        let sand = r.block_key("minecraft:soul_sand");
        r.block_part(sand, Grow { back: false });
        // Mud's collision shape is soul sand's, 14/16 high.
        let mud = r.block_key("minecraft:mud");
        r.block_part(mud, Grow { back: true });
    }
}

fn entity_key(lp: &sunrise_gameplay::game::server_side::ServerTurn, id: u32) -> Option<EntityKey> {
    lp.common
        .lv
        .store
        .by_id(mod_api::EntityId::new(id)?)
        .and_then(|occupant| occupant.entity_key())
}

fn entity_y(lp: &sunrise_gameplay::game::server_side::ServerTurn, entity: EntityRef) -> f64 {
    let key = entity_key(lp, entity.id().get()).unwrap();
    lp.common.lv.store.base(key).unwrap().position().y
}

/// The y of guest `conn` on the server.
fn guest_y(game: &sunrise_gameplay::game::ServerGame<'_>, conn: u32) -> f64 {
    let key = game
        .server
        .lan
        .as_ref()
        .unwrap()
        .hub
        .guest(conn)
        .unwrap()
        .player;
    game.server
        .players
        .get(key)
        .unwrap()
        .body_view()
        .body
        .position()[1]
}

/// Stands a new guest `conn` on the block at `POS`; returns what is sent to it.
fn guest_on_block(
    game: &mut sunrise_gameplay::game::ServerGame<'_>,
    lp: &mut sunrise_gameplay::game::server_side::ServerTurn,
    conn: u32,
) -> Receiver<Out> {
    let rx =
        sunrise_gameplay::game::native_guest_turn_tests::add_fixture_guest_listening(game, conn);
    sunrise_gameplay::game::native_guest_turn_tests::give_admitted_guest_body(
        game,
        lp,
        conn,
        PlayerMotion::new(game.motion, Vec3::new(0.5, SAND_TOP, 0.5)),
        true,
    );
    game.server
        .lan
        .as_mut()
        .unwrap()
        .hub
        .update_guest(conn, |guest| guest.loaded = true);
    rx
}

/// Where the position packets waiting in `rx` leave a client's player that stood at height `y`.
fn client_y(rx: &Receiver<Out>, mut y: f64) -> f64 {
    let bodies = rx.try_iter().flat_map(|out| match out {
        Out::Packet(body) => vec![body],
        Out::Packets(bodies) => bodies,
        Out::Disconnect(_) => panic!("unexpected disconnect"),
    });
    for body in bodies {
        let mut reader = Reader::new(&body);
        let id = reader.varint().unwrap();
        if let Clientbound::PlayerPosition(p) = Clientbound::decode(id, reader.rest()).unwrap() {
            y = if p.relatives & relative::Y != 0 {
                y + p.position[1]
            } else {
                p.position[1]
            };
        }
    }
    y
}

/// A body of `kind` at `at` that stays where it is put.
fn summon(
    game: &mut sunrise_gameplay::game::ServerGame<'_>,
    lp: &mut sunrise_gameplay::game::server_side::ServerTurn,
    kind: &str,
    at: [f64; 3],
) -> EntityRef {
    let nbt: Compound = [
        ("NoGravity".into(), Tag::Byte(1)),
        ("NoAI".into(), Tag::Byte(1)),
        ("Silent".into(), Tag::Byte(1)),
    ]
    .into_iter()
    .collect();
    let level = game.level(lp, lp.common.lv.dim().id()).expect("level");
    game.level_summon(lp, level, kind, at, nbt)
        .expect("summon write")
        .unwrap_or_else(|| panic!("a {kind}"))
}

fn assert_at(y: f64, expected: f64, what: &str) {
    assert!(
        (y - expected).abs() < 1e-6,
        "{what} is at y {y}, not {expected}"
    );
}

/// Puts `block` at `POS`, runs its part's random tick as a guest's turn does, and returns with
/// the level's events still unprocessed: the push is queued, the writes are done.
fn random_tick_the_block(
    game: &mut sunrise_gameplay::game::ServerGame<'_>,
    lp: &mut sunrise_gameplay::game::server_side::ServerTurn,
    block: &str,
) {
    let sand = game.pack.assets.registry.default_state(block).unwrap();
    lp.common
        .lv
        .world
        .set(POS[0], POS[1], POS[2], sand)
        .unwrap();
    let mut handled = false;
    game.as_player(lp, 12, |game, lp| {
        game.with_level(lp, |_, level, ticks| {
            level.native_random_tick(
                ticks,
                LevelDimension::Overworld,
                BlockPos::new(POS[0], POS[1], POS[2]),
                sand,
                &mut handled,
            );
        });
    })
    .unwrap();
}

fn with_grow_mod(test: impl FnOnce(&mut sunrise_gameplay::game::ServerGame<'_>)) {
    let mods: mod_api::Mods = vec![mod_api::ModEntry::new("push-up", Box::new(GrowMod))].into();
    sunrise_gameplay_common::game::api_values::install_parts(&mods).unwrap();
    mod_platform::testing::with_mods(mods, || {
        sunrise_gameplay::game::native_guest_turn_tests::with_resident_guests(|game| {
            game.with_turn(|game, _| {
                game.options.dedicated = Some(Vec::new());
            });
            test(game);
        });
    });
}

/// The push the part queued: both states, at its position, once.
fn assert_one_push(
    lp: &sunrise_gameplay::game::server_side::ServerTurn,
    old: sunrise_world::registry::BlockStateId,
    new: sunrise_world::registry::BlockStateId,
) {
    let pushes: Vec<_> = lp
        .common
        .lv
        .level_events
        .iter()
        .filter(|event| matches!(event, LevelEvent::PushEntitiesUp { .. }))
        .collect();
    assert_eq!(
        pushes,
        [&LevelEvent::PushEntitiesUp {
            pos: BlockPos::new(POS[0], POS[1], POS[2]),
            old,
            new,
        }]
    );
}

#[test]
#[ignore = "daily"]
fn a_block_that_grows_in_random_tick_lifts_the_player_and_a_pig_onto_itself() {
    with_grow_mod(|game| {
        game.with_turn(|game, lp| {
            let sand = game
                .pack
                .assets
                .registry
                .default_state("minecraft:soul_sand")
                .unwrap();
            let stone = game
                .pack
                .assets
                .registry
                .default_state("minecraft:stone")
                .unwrap();
            let pig = summon(game, lp, "minecraft:pig", [0.5, SAND_TOP, 0.5]);
            let rx = guest_on_block(game, lp, 14);
            random_tick_the_block(game, lp, "minecraft:soul_sand");

            // Queued before the write, run after it: the block is full and nobody has moved yet.
            assert_eq!(lp.common.lv.world.block(POS[0], POS[1], POS[2]), stone);
            assert_one_push(lp, sand, stone);
            assert_at(
                guest_y(game, 14),
                SAND_TOP,
                "the player before the events run",
            );
            assert_at(entity_y(lp, pig), SAND_TOP, "the pig before the events run");
            assert_at(
                client_y(&rx, SAND_TOP),
                SAND_TOP,
                "the client before the events run",
            );

            game.server_process_level_events(lp).unwrap();
            assert_at(guest_y(game, 14), FULL_TOP, "the player");
            assert_at(entity_y(lp, pig), FULL_TOP, "the pig");
            assert_at(client_y(&rx, SAND_TOP), FULL_TOP, "the client's player");
        });
    });
}

#[test]
#[ignore = "daily"]
fn a_block_that_is_short_again_before_the_queued_push_runs_still_lifts() {
    with_grow_mod(|game| {
        game.with_turn(|game, lp| {
            let mud = game
                .pack
                .assets
                .registry
                .default_state("minecraft:mud")
                .unwrap();
            let pig = summon(game, lp, "minecraft:pig", [0.5, SAND_TOP, 0.5]);
            random_tick_the_block(game, lp, "minecraft:mud");
            assert_eq!(lp.common.lv.world.block(POS[0], POS[1], POS[2]), mud);

            game.server_process_level_events(lp).unwrap();
            assert_at(entity_y(lp, pig), FULL_TOP, "the pig");
        });
    });
}

#[test]
#[ignore = "daily"]
fn a_pig_riding_a_boat_stays_in_the_boat_when_the_block_under_it_grows() {
    with_grow_mod(|game| {
        game.with_turn(|game, lp| {
            let boat = summon(game, lp, "minecraft:oak_boat", [0.5, SAND_TOP, 0.5]);
            let pig = summon(game, lp, "minecraft:pig", [0.5, SAND_TOP + 0.5, 0.5]);
            game.entity_start_riding(lp, pig, boat, true).unwrap();
            let seat = |lp: &sunrise_gameplay::game::server_side::ServerTurn| {
                lp.common
                    .lv
                    .store
                    .riding()
                    .vehicle_of(ServerOccupant::Entity(
                        entity_key(lp, pig.id().get()).unwrap(),
                    ))
            };
            let boat_occupant = Some(ServerOccupant::Entity(
                entity_key(lp, boat.id().get()).unwrap(),
            ));
            assert_eq!(seat(lp), boat_occupant);

            random_tick_the_block(game, lp, "minecraft:soul_sand");
            game.server_process_level_events(lp).unwrap();

            // The boat stood in the added part and is on the full block; the pig never left it
            // (a rider isn't lifted on its own, it follows its vehicle's tick).
            assert_at(entity_y(lp, boat), FULL_TOP, "the boat");
            assert_eq!(seat(lp), boat_occupant, "the pig is still in the boat");
            assert!(
                entity_y(lp, pig) >= entity_y(lp, boat),
                "the pig sits on the boat"
            );
        });
    });
}

#[test]
#[ignore = "daily"]
fn a_transaction_pushes_entities_up_at_the_commit_and_not_after_an_abort() {
    use sunrise_gameplay::game::journal_level_write::JournalLevelWrite;
    use sunrise_gameplay_common::game::transactions::TransactionsGameExt as _;

    sunrise_gameplay::game::native_entity_refs::tests::with_game(|game| {
        game.with_turn(|game, lp| {
            game.native_lifecycle
                .begin_open(Some(mod_api::Authority::IntegratedServer));
            game.options.dedicated = Some(Vec::new());
            game.native_level_opened(lp, Dim::Overworld);
            lp.common
                .lv
                .world
                .chunks
                .insert((0, 0), Arc::new(sunrise_level::chunk::Chunk::empty(0, 0)));
            lp.lv.streaming.forced.insert((0, 0));
            game.native_joins_skip(lp);
            let level = game.level(lp, "minecraft:overworld").unwrap();
            let sand = game
                .pack
                .assets
                .registry
                .default_state("minecraft:soul_sand")
                .unwrap();
            let stone = game
                .pack
                .assets
                .registry
                .default_state("minecraft:stone")
                .unwrap();

            // The last pass writes the short block back before the commit.
            for (commit, back) in [(false, false), (true, false), (true, true)] {
                let pig = summon(game, lp, "minecraft:pig", [0.5, SAND_TOP, 0.5]);
                lp.common
                    .lv
                    .world
                    .set(POS[0], POS[1], POS[2], sand)
                    .unwrap();
                let from = entity_y(lp, pig);
                game.storage_scope(lp, |game, lp, _| {
                    {
                        let mut host = JournalLevelWrite::new(lp, game, level).unwrap();
                        let host: &mut dyn LevelWriteHost = &mut host;
                        let old = host.block_state(POS).unwrap();
                        let full = host.block_state_id("minecraft:stone").unwrap();
                        assert!(host.push_entities_up(POS, old, full));
                        let flags = BlockUpdateFlags::CLIENTS | BlockUpdateFlags::KNOWN_SHAPE;
                        assert!(host.set_block(POS, full, flags));
                        if back {
                            assert!(host.set_block(POS, old, flags));
                        }
                    }
                    // The writes are staged in the level; the push waits for the root commit.
                    let held = if back { sand } else { stone };
                    assert_eq!(lp.common.lv.world.block(POS[0], POS[1], POS[2]), held);
                    assert_at(entity_y(lp, pig), from, "the pig inside the transaction");
                    ((), commit)
                });
                if commit {
                    let held = if back { sand } else { stone };
                    assert_eq!(lp.common.lv.world.block(POS[0], POS[1], POS[2]), held);
                    assert_at(entity_y(lp, pig), FULL_TOP, "the pig after the commit");
                } else {
                    assert_eq!(lp.common.lv.world.block(POS[0], POS[1], POS[2]), sand);
                    assert_at(entity_y(lp, pig), SAND_TOP, "the pig after the abort");
                }
            }
        });
    });
}
