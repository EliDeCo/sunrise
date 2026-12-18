//! The `recipe_book_changed` hook: declarations the mod API generator reads (see `hooks/mod.rs`).

pub trait Hooks {
    /// The player's recipe book changed: the server added, replaced or
    /// removed entries, including the book sync at join. Payload-free by
    /// design: re-query `known_recipes` and `recipe_book_ids` in the
    /// handler, which return the new numbering once this fires. It fires
    /// once per applied update, not once per recipe in a packet; updates
    /// that arrive before the window has its player (the join sync) fire
    /// once when the player exists, and one update cannot fire twice.
    /// `recipes_received` is a different event (the server's datapack
    /// recipe types after join or reload); a recipe book change does not
    /// fire it. Client-side.
    #[hook(
        target = "sunrise_client_gameplay::game::native_hooks::base::ClientGame<'_>::native_recipe_book_changed",
        dispatch = "flat",
        side = "client",
        contract = "listen"
    )]
    fn recipe_book_changed();
}
