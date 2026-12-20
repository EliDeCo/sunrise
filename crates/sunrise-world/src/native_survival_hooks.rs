//! Callbacks into the executable for the survival Parts (`can_survive`, `can_sustain_plant`,
//! `may_place_on`) while a region generates: a placement or a predicate on a worldgen worker
//! asks whether a block survives where no game and no live level is at hand.
use crate::{
    block_support::SupportType,
    fluid::{FluidKind, FluidState},
    registry::{BlockRegistry, BlockStateId},
};
use std::sync::OnceLock;
use sunrise_core::{
    geometry::{Direction, VoxelShape},
    level_key::LevelKey,
};

/// What a survival Part reads of the region being generated. Reads only: a Part can neither
/// write the region nor draw from the feature's random.
pub trait SurvivalRead {
    /// The registry the region's states belong to.
    fn registry(&self) -> &'static BlockRegistry;
    /// The level the region belongs to; None where the generator does not know it.
    fn level_key(&self) -> Option<LevelKey>;
    /// The block at `pos`: void air outside the build height, None outside the region.
    fn block_state(&self, pos: [i32; 3]) -> Option<BlockStateId>;
    /// The fluid at `pos`, None outside the region.
    fn fluid_state(&self, pos: [i32; 3]) -> Option<FluidState>;
    /// Whether the fluid tag `tag` (`minecraft:water`) has `fluid`.
    fn fluid_in_tag(&self, tag: &str, fluid: FluidKind) -> bool;
    /// Whether `pos` is in the region and inside the build height.
    fn is_loaded(&self, pos: [i32; 3]) -> bool;
    /// The inclusive minimum and exclusive maximum build height.
    fn build_height(&self) -> (i32, i32);
    /// `BlockState.isFaceSturdy` of the block at `pos`; None where it cannot be read.
    fn face_sturdy(&self, pos: [i32; 3], face: Direction, support: SupportType) -> Option<bool>;
    /// The collision shape of the block at `pos`; None where it cannot be read.
    fn collision_shape(&self, pos: [i32; 3]) -> Option<VoxelShape>;
}

/// What the Parts asked one survival question decided.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum SurvivalAnswer {
    /// No Part answered: the next rule does.
    Unanswered,
    /// A Part's answer, in place of the rule's.
    Answer(bool),
    /// The rule belongs to a disabled mod: the block stays where it already is, and a new
    /// placement is refused.
    Inert,
}

/// Asks the Parts of one block about a plant `state` over `ground` at `ground_pos`.
pub type GroundQuestion =
    fn(&dyn SurvivalRead, BlockStateId, BlockStateId, [i32; 3]) -> SurvivalAnswer;

/// Survival questions of world generation, installed before any world opens.
#[derive(Clone, Copy)]
pub struct NativeSurvivalHooks {
    /// Whether any Part answers one of the questions below. Asked before each, so a game without
    /// such a mod keeps the plain rules.
    pub listened: fn() -> bool,
    /// `can_survive`: the candidate state, which need not be in the region yet, at a position.
    pub can_survive: fn(&dyn SurvivalRead, BlockStateId, [i32; 3]) -> SurvivalAnswer,
    /// `can_sustain_plant`: the soil's answer.
    pub can_sustain_plant: GroundQuestion,
    /// `may_place_on`: the plant's answer, after the soil left the decision to it.
    pub may_place_on: GroundQuestion,
}

static HOOKS: OnceLock<NativeSurvivalHooks> = OnceLock::new();

#[cfg(test)]
thread_local! {
    /// The hooks a test installs on its own thread, in place of the process-wide ones.
    static TEST_HOOKS: std::cell::Cell<Option<NativeSurvivalHooks>> =
        const { std::cell::Cell::new(None) };
}

/// Install the process-wide callbacks once; a second installation keeps the first.
pub fn install(hooks: NativeSurvivalHooks) -> Result<(), NativeSurvivalHooks> {
    HOOKS.set(hooks)
}

/// Run `with` while this thread asks a test's own `hooks`.
#[cfg(test)]
pub(crate) fn with_test_hooks<T>(hooks: NativeSurvivalHooks, with: impl FnOnce() -> T) -> T {
    struct Restore(Option<NativeSurvivalHooks>);
    impl Drop for Restore {
        fn drop(&mut self) {
            TEST_HOOKS.set(self.0);
        }
    }
    let _restore = Restore(TEST_HOOKS.replace(Some(hooks)));
    with()
}

/// The hooks to ask, or None while no Part answers a survival question.
#[inline]
pub(crate) fn listening() -> Option<NativeSurvivalHooks> {
    #[cfg(test)]
    if let Some(hooks) = TEST_HOOKS.get() {
        return (hooks.listened)().then_some(hooks);
    }
    HOOKS.get().filter(|hooks| (hooks.listened)()).copied()
}
