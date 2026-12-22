//! The `sign_default_text` hook: declarations the mod API generator reads (see `hooks/mod.rs`).

pub trait Hooks {
    /// The text a new sign of your content block starts with
    /// (`SignBlockEntity.createDefaultSignText`), asked when its block entity is created
    /// by a placement, a command or any level write, before anything else touches the sign,
    /// and for any missing or unreadable side when a content sign is loaded in a level
    /// (for example from a partial command, structure, or `block_entity_data`).
    /// `state` is the sign's placed state. Put `Some(SignDefaultText)` in `answer` to give
    /// the front and back text (colour, glow and lines); left empty, the block's declared
    /// `sign_text_color` and `sign_text_glow` apply (black and unlit when it declares none).
    /// Only a content sign is asked: a vanilla sign is never, and any present readable side
    /// on a saved sign, chunk load, or `block_entity_data` keeps the text it has.
    /// Register the Part on your sign block and answer on both sides alike, as a client builds
    /// the same entity from the same write.
    /// Diverges from upstream: new hook (NeoForge has no event; mods override
    /// `createDefaultSignText` on their own `SignBlockEntity`).
    #[hook(
        receiver = "read",
        dispatch = "flat",
        side = "both",
        contract = "replace",
        out = "answer",
        scope = "block",
        key = "state",
        target = "sunrise_gameplay_common::game::native_hooks::base::GameLevel<'_>::native_sign_default_text",
        neoforge = "none (vanilla SignBlockEntity.createDefaultSignText; NeoForge adds no event for it)"
    )]
    fn sign_default_text(state: BlockState, answer: &mut Option<SignDefaultText>);
}
