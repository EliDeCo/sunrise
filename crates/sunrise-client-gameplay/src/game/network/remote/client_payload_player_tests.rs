//! `IPayloadContext::player` on the client: `ClientPayloadContext.player` reads `Minecraft.player`.

use super::client_break_progress_tests::connect_menu_test;
use crate::game::ClientGame;
use crate::game::native_entity_refs::tests::{run_fresh_cases, with_client_game};
use mod_api::{
    Hooks, IPayloadContext, IPayloadHandler, PayloadBytes, PayloadContextError, PayloadHandleError,
    PayloadId, PlayerRef, Registrar,
};
use std::sync::{Arc, Mutex};
use sunrise_protocol::{
    packets::{
        configuration::CustomPayload,
        play::{self, Clientbound as C},
    },
    payload_negotiation::Phase,
};
use sunrise_sim::raw_payloads::{Incoming, Transport};

const PLAY: &str = "payload_player:play";
const CONFIG: &str = "payload_player:config";

type Seen = Arc<Mutex<Vec<Result<PlayerRef, PayloadContextError>>>>;

struct Receiver(Seen);
impl IPayloadHandler for Receiver {
    fn handle(
        &self,
        _: PayloadBytes,
        cx: &mut dyn IPayloadContext,
    ) -> Result<(), PayloadHandleError> {
        self.0.lock().unwrap().push(cx.player());
        Ok(())
    }
}

struct Registers(Seen);
#[mod_api::__subscriptions]
impl Hooks for Registers {
    fn register(&self, registrar: &mut dyn Registrar, _: &mod_api::RegistrationContext) {
        let mut handlers = registrar.payload_handlers();
        let mut channels = handlers.registrar("1").optional();
        let receiver = Arc::new(Receiver(self.0.clone()));
        channels.play_to_client(PayloadId(PLAY.into()), Some(receiver.clone()));
        channels.configuration_to_client(PayloadId(CONFIG.into()), Some(receiver));
    }
}

/// Runs one payload of `channel` on the main thread and returns what `player()` answered.
fn asked(
    game: &mut ClientGame<'_>,
    lp: &mut crate::game::ClientTurn,
    seen: &Seen,
    phase: Phase,
    channel: &str,
) -> Result<PlayerRef, PayloadContextError> {
    let session = &game.client.remote.as_ref().unwrap().session;
    let endpoint = session.payload_endpoint();
    let payload = CustomPayload {
        channel: channel.into(),
        data: Vec::new(),
    };
    let incoming = Incoming::new(session.payload_transport(), phase, payload).unwrap();
    game.run_payload(lp, endpoint, incoming);
    seen.lock().unwrap().pop().expect("the handler ran")
}

fn configure(transport: &Transport) {
    transport.begin_configuration();
    transport
        .accept(transport.local.manifest.entries())
        .unwrap();
}

fn spawn(dimension: &str) -> play::SpawnInfo {
    play::SpawnInfo {
        dimension_type: 0,
        dimension: dimension.into(),
        seed: 0,
        game_type: 0,
        previous_game_type: None,
        debug: false,
        flat: true,
        last_death: None,
        portal_cooldown: 0,
        sea_level: 63,
    }
}

fn login() -> play::Login {
    play::Login {
        player_id: 7,
        hardcore: false,
        levels: vec!["minecraft:overworld".into(), "minecraft:the_nether".into()],
        max_players: 20,
        chunk_radius: 2,
        simulation_distance: 2,
        reduced_debug_info: false,
        show_death_screen: true,
        limited_crafting: false,
        spawn: spawn("minecraft:overworld"),
        online_mode: false,
        enforces_secure_chat: false,
    }
}

#[test]
#[ignore = "daily"]
fn payloads_see_the_local_player_from_the_play_login() {
    let module = module_path!().split_once("::").unwrap().1;
    let selector = format!("{module}::payloads_see_the_local_player_from_the_play_login");
    if run_fresh_cases(
        &selector,
        "SUNRISE_CLIENT_PAYLOAD_PLAYER_CHILD",
        &["player"],
    ) {
        return;
    }
    let seen = Seen::default();
    let mods: mod_api::Mods = vec![mod_api::ModEntry::new(
        "payload_player",
        Box::new(Registers(seen.clone())),
    )]
    .into();
    mod_platform::testing::with_mods(mods, || {
        with_client_game(|game| {
            game.with_here(|game, lp| {
                let (_peer, _writer) = connect_menu_test(game, lp);
                let transport = game
                    .client
                    .remote
                    .as_ref()
                    .unwrap()
                    .session
                    .payload_transport()
                    .clone();
                let none = Err(PayloadContextError::NoPlayer);
                configure(&transport);
                assert_eq!(asked(game, lp, &seen, Phase::Configuration, CONFIG), none);
                transport.finish_configuration().unwrap();
                assert_eq!(asked(game, lp, &seen, Phase::Play, PLAY), none);

                // No position packet yet: the player has no body, but it exists.
                game.handle_packet(lp, C::Login(login())).unwrap();
                assert!(lp.common.pl.player.as_ref().is_none());
                let first = asked(game, lp, &seen, Phase::Play, PLAY).expect("a player at login");
                assert_eq!(Some(first), game.client_local_player());
                assert_eq!(transport.player(), Some(first), "network-thread handlers");
                assert!(game.client_player_body(first).is_some());

                game.handle_packet(
                    lp,
                    C::Respawn(play::Respawn {
                        spawn: spawn("minecraft:the_nether"),
                        keep: 0,
                    }),
                )
                .unwrap();
                let moved = asked(game, lp, &seen, Phase::Play, PLAY).unwrap();
                assert_ne!(moved, first);
                assert_eq!(Some(moved), game.client_local_player());

                let own = first.uuid();
                game.handle_packet(
                    lp,
                    C::PlayerInfoRemove(play::PlayerInfoRemove { uuids: vec![own] }),
                )
                .unwrap();
                game.handle_packet(
                    lp,
                    C::PlayerInfoUpdate(play::PlayerInfoUpdate {
                        actions: 0,
                        entries: vec![play::PlayerInfo {
                            uuid: own,
                            ..Default::default()
                        }],
                    }),
                )
                .unwrap();
                let listed = asked(game, lp, &seen, Phase::Play, PLAY).unwrap();
                assert_ne!(listed, moved);
                assert_eq!(Some(listed), game.client_local_player());

                configure(&transport);
                assert_eq!(asked(game, lp, &seen, Phase::Configuration, CONFIG), none);
                transport.finish_configuration().unwrap();
                assert_eq!(asked(game, lp, &seen, Phase::Play, PLAY), none);
            })
        });
    });
}

use sunrise_gameplay_common::game::payload_transport::PayloadTransportGameExt1 as _;
