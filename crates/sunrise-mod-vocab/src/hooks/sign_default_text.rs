//! The `sign_default_text` hook: declarations the mod API generator reads (see `hooks/mod.rs`).

pub trait Hooks {
    /// The default text a sign of your content block uses (where vanilla
    /// `SignBlockEntity` initializes both sides to `SignText.EMPTY`), asked when its
    /// block entity is created in a live level by a placement, a command or any level
    /// write, and for any missing or unreadable `front_text`/`back_text` side when a
    /// content sign is loaded in a live level (by a command, live structure placement,
    /// item `block_entity_data` / components, or client `BlockEntityData`). `state` is
    /// the sign's placed state. Put `Some(SignDefaultText)` in `answer` to give the
    /// front and back text (colour, glow and lines); left empty, the block's declared
    /// `sign_text_color` and `sign_text_glow` apply (black and unlit when it declares
    /// none). This is a Sunrise content-sign-only contract: vanilla `minecraft:` signs
    /// are never asked and always decode missing or unreadable sides as `SignText.EMPTY`,
    /// ordinary content signs without declared text or a hook do the same, and any
    /// present readable side keeps its loaded text. Chunk loads and worldgen structure
    /// promotion do not call `sign_default_text` (they fall back only to the block's
    /// statically declared `sign_text_color` and `sign_text_glow`). Register the Part on
    /// your sign block and answer on both sides alike, as a client builds the same
    /// entity from the same write.
    /// Diverges from upstream: new hook (NeoForge has no event; mods customize their own
    /// `SignBlockEntity` subclass).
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
