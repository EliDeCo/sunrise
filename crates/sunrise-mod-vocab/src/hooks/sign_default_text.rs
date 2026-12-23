//! The `sign_default_text` hook: declarations the mod API generator reads (see `hooks/mod.rs`).

pub trait Hooks {
    /// The text a new sign of your content block starts with (where vanilla
    /// `SignBlockEntity` initializes both sides to `SignText.EMPTY` in its constructor),
    /// asked when its block entity is created by a placement, a command or any level
    /// write, before anything else touches the sign. `state` is the sign's placed state.
    /// Put `Some(SignDefaultText)` in `answer` to give the front and back text (colour,
    /// glow and lines); left empty, the block's declared `sign_text_color` and
    /// `sign_text_glow` apply (black and unlit when it declares none). Only a content
    /// sign is asked: a vanilla sign is never, and a saved sign, a chunk load or
    /// `block_entity_data` keeps its own text (with missing or unreadable sides decoding
    /// as `SignText.EMPTY`, matching `SignBlockEntity.loadAdditional`). Register the Part
    /// on your sign block and answer on both sides alike, as a client builds the same
    /// entity from the same write.
    /// Diverges from upstream: new hook (NeoForge has no event; mods customize their own
    /// `SignBlockEntity` subclass at construction time).
    #[hook(
        receiver = "read",
        dispatch = "flat",
        side = "both",
        contract = "replace",
        out = "answer",
        scope = "block",
        key = "state",
        target = "sunrise_gameplay_common::game::native_hooks::base::GameLevel<'_>::native_sign_default_text",
        neoforge = "none (vanilla SignBlockEntity initializes both sides to SignText.EMPTY in its constructor; NeoForge adds no event for it)"
    )]
    fn sign_default_text(state: BlockState, answer: &mut Option<SignDefaultText>);
}
