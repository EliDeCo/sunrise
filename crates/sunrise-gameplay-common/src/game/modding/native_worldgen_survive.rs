//! The engine side of the survival Parts (`can_survive`, `can_sustain_plant`, `may_place_on`)
//! while a region generates, on the worldgen workers. It reads the Parts and tags the server
//! published (`native_worldgen_parts`), never a game thread's tables; a live level asks through
//! `LevelView` instead.
use super::native_world_read_common::{api_fluid_state, block_face_direction, engine_fluid_kind};
use super::native_worldgen::WorkerResources;
use super::{native_block_states, native_hooks, native_worldgen_parts};
use mod_api::{
    BlockFace, BlockKey, BlockMetadata, BlockState, DimensionKey, FeatureFlags, FluidKey,
    FluidState, HookId, Identifier, ItemKey, LevelHost, LevelSide, LightLayer, SupportType, TagKey,
    TagMembers, Tags,
};
use sunrise_core::{dimension::Dimension, level_key::LevelKey, position::BlockPos};
use sunrise_world::block_support::SupportType as EngineSupport;
use sunrise_world::native_survival_hooks::{NativeSurvivalHooks, SurvivalAnswer, SurvivalRead};
use sunrise_world::registry::{BlockRegistry, BlockStateId as EngineState};

/// The callbacks the executable installs.
pub const HOOKS: NativeSurvivalHooks = NativeSurvivalHooks {
    listened,
    can_survive,
    can_sustain_plant,
    may_place_on,
};

/// Whether any Part answers a survival question, so a game without one reads nothing more.
pub fn listened() -> bool {
    [
        HookId::CanSurvive,
        HookId::CanSustainPlant,
        HookId::MayPlaceOn,
    ]
    .into_iter()
    .any(mod_api::__private::has_part_hook)
}

fn can_survive(level: &dyn SurvivalRead, state: EngineState, pos: [i32; 3]) -> SurvivalAnswer {
    ask(level, HookId::CanSurvive, state, |view, answer, inert| {
        let Ok(state) = view.resources.index.to_api(state) else {
            return;
        };
        mod_api::dispatch_can_survive(
            LevelSide::Server(view),
            view.level_dimension(),
            block_pos(pos),
            state,
            answer,
            inert,
        );
    })
}

fn can_sustain_plant(
    level: &dyn SurvivalRead,
    state: EngineState,
    ground: EngineState,
    ground_pos: [i32; 3],
) -> SurvivalAnswer {
    ask(
        level,
        HookId::CanSustainPlant,
        ground,
        |view, answer, inert| {
            let Some((state, ground)) = view.states(state, ground) else {
                return;
            };
            mod_api::dispatch_can_sustain_plant(
                LevelSide::Server(view),
                view.level_dimension(),
                state,
                ground,
                block_pos(ground_pos),
                answer,
                inert,
            );
        },
    )
}

fn may_place_on(
    level: &dyn SurvivalRead,
    state: EngineState,
    ground: EngineState,
    ground_pos: [i32; 3],
) -> SurvivalAnswer {
    ask(level, HookId::MayPlaceOn, state, |view, answer, inert| {
        let Some((state, ground)) = view.states(state, ground) else {
            return;
        };
        mod_api::dispatch_may_place_on(
            LevelSide::Server(view),
            view.level_dimension(),
            state,
            ground,
            block_pos(ground_pos),
            answer,
            inert,
        );
    })
}

/// Dispatches `hook` to the published Parts of `asked`'s block. The dispatch contains a Part
/// that panics and goes on as if it had not answered.
fn ask(
    level: &dyn SurvivalRead,
    hook: HookId,
    asked: EngineState,
    dispatch: impl FnOnce(&WorkerLevel<'_>, &mut Option<bool>, &mut bool),
) -> SurvivalAnswer {
    if !mod_api::__private::has_part_hook(hook) {
        return SurvivalAnswer::Unanswered;
    }
    let registry = level.registry();
    let Ok(resources) = WorkerResources::get(registry) else {
        return SurvivalAnswer::Unanswered;
    };
    native_worldgen_parts::in_feature(|| {
        if !resources.index.worldgen_listens(hook, asked) {
            return SurvivalAnswer::Unanswered;
        }
        let view = WorkerLevel {
            level,
            registry,
            resources,
        };
        let (mut answer, mut inert) = (None, false);
        mod_api::__private::with_worldgen_parts(|| dispatch(&view, &mut answer, &mut inert));
        match answer {
            _ if inert => SurvivalAnswer::Inert,
            Some(answer) => SurvivalAnswer::Answer(answer),
            None => SurvivalAnswer::Unanswered,
        }
    })
}

fn block_pos([x, y, z]: [i32; 3]) -> BlockPos {
    BlockPos::new(x, y, z)
}

/// The region being generated, as a Part reads a server's level. It answers every read: what a
/// region without light, block entities, weather and time cannot tell is dark, absent, dry or
/// unknown.
struct WorkerLevel<'a> {
    level: &'a dyn SurvivalRead,
    registry: &'static BlockRegistry,
    resources: &'static WorkerResources,
}

impl WorkerLevel<'_> {
    fn level_dimension(&self) -> Dimension {
        Dimension::of_level(self.level.level_key().unwrap_or(LevelKey::OVERWORLD))
    }
    fn states(&self, state: EngineState, ground: EngineState) -> Option<(BlockState, BlockState)> {
        let index = &self.resources.index;
        Some((index.to_api(state).ok()?, index.to_api(ground).ok()?))
    }
    fn engine_state(&self, state: BlockState) -> Option<EngineState> {
        self.resources.index.to_engine(state).ok()
    }
}

impl LevelHost for WorkerLevel<'_> {
    fn block_face_sturdy(
        &self,
        pos: [i32; 3],
        face: BlockFace,
        support: SupportType,
    ) -> Option<bool> {
        let support = match support {
            SupportType::Full => EngineSupport::Full,
            SupportType::Center => EngineSupport::Center,
            SupportType::Rigid => EngineSupport::Rigid,
            _ => return None,
        };
        self.level
            .face_sturdy(pos, block_face_direction(face), support)
    }
    fn can_see_sky(&self, _: [i32; 3]) -> Option<bool> {
        Some(false)
    }
    fn block_entity_data(&self, _: mod_api::BlockEntityRef) -> Option<mod_api::Compound> {
        None
    }
    fn block_state(&self, pos: [i32; 3]) -> Option<BlockState> {
        self.resources
            .index
            .to_api(self.level.block_state(pos)?)
            .ok()
    }
    fn state_block(&self, state: BlockState) -> Option<&str> {
        Some(&*self.registry.state(self.engine_state(state)?)?.name)
    }
    /// `minecraft:oak_stairs[facing=east]`, the properties left out at their default. A property
    /// the block lacks, or a value it cannot take, is refused.
    fn block_state_id(&self, name: &str) -> Option<BlockState> {
        let (block, properties) = match name.split_once('[') {
            Some((block, rest)) => (block, rest.strip_suffix(']')?),
            None => (name, ""),
        };
        let block = Identifier::parse(block).ok()?;
        let mut state = self.registry.default_state(block.as_str())?;
        for property in properties
            .split(',')
            .filter(|property| !property.is_empty())
        {
            let (key, value) = property.split_once('=')?;
            state = native_hooks::with_property(self.registry, state, key, value)?;
        }
        self.resources.index.to_api(state).ok()
    }
    fn block_state_default(&self, block: BlockKey) -> Option<BlockState> {
        BlockState::of(self.resources.metadata, block, &[]).ok()
    }
    fn state_string(&self, state: BlockState) -> Option<String> {
        self.registry
            .state(self.engine_state(state)?)
            .map(native_block_states::serialize)
    }
    fn min_y(&self) -> i32 {
        self.level.build_height().0
    }
    fn height(&self) -> i32 {
        let (min, max) = self.level.build_height();
        max - min
    }
    fn tags(&self) -> &dyn Tags {
        self
    }
    fn fluid_state(&self, pos: [i32; 3]) -> Option<FluidState> {
        self.level
            .is_loaded(pos)
            .then(|| self.level.fluid_state(pos))
            .flatten()
            .and_then(api_fluid_state)
    }
    fn state_with_property(&self, state: BlockState, key: &str, value: &str) -> Option<BlockState> {
        let state =
            native_hooks::with_property(self.registry, self.engine_state(state)?, key, value)?;
        self.resources.index.to_api(state).ok()
    }
    /// No light engine has run, as the region's own rules read it (`MushroomBlock.canSurvive`).
    fn brightness(&self, _: LightLayer, _: [i32; 3]) -> i32 {
        0
    }
    fn raw_brightness(&self, _: [i32; 3], _: i32) -> i32 {
        0
    }
    fn is_loaded(&self, pos: [i32; 3]) -> bool {
        self.level.is_loaded(pos)
    }
    fn is_raining_at(&self, _: [i32; 3]) -> bool {
        false
    }
    fn dimension(&self) -> Option<DimensionKey> {
        self.level
            .level_key()
            .map(|key| mod_api::__private::dimension_key(key.id()))
    }
    fn enabled_features(&self) -> FeatureFlags {
        FeatureFlags::new(Vec::new().into())
    }
    fn collision_shape(&self, pos: [i32; 3]) -> Option<mod_api::VoxelShape> {
        self.level
            .collision_shape(pos)
            .map(mod_api::__private::voxel_shape_from_core)
    }
}

/// The block tags the server published and the region's fluid tags. The other registries' tags
/// are not at hand on a worker.
impl Tags for WorkerLevel<'_> {
    fn key(&self, id: &Identifier) -> Option<TagKey> {
        mod_api::__private::tag_key(id)
    }
    fn is_in_tag(&self, _: ItemKey, _: TagKey<ItemKey>) -> Option<bool> {
        None
    }
    fn item_tags(&self, _: ItemKey) -> Option<Vec<Identifier>> {
        None
    }
    fn item_tag_names(&self) -> Option<Vec<Identifier>> {
        None
    }
    fn block_in_tag(&self, block: BlockKey, tag: TagKey<BlockKey>) -> Option<bool> {
        let block = self.resources.metadata.name(block).ok()?;
        mod_api::__private::with_tag_name(tag.untyped(), |tag| {
            native_worldgen_parts::block_id_in_tag(block, tag?)
        })
    }
    fn fluid_in_tag(&self, fluid: FluidKey, tag: TagKey<FluidKey>) -> Option<bool> {
        let fluid = engine_fluid_kind(fluid)?;
        mod_api::__private::with_tag_name(tag.untyped(), |tag| {
            Some(self.level.fluid_in_tag(tag?, fluid))
        })
    }
    fn items(&self, _: TagKey<ItemKey>) -> TagMembers<ItemKey> {
        TagMembers::Unavailable
    }
    fn fluids(&self, _: TagKey<FluidKey>) -> TagMembers<FluidKey> {
        TagMembers::Unavailable
    }
    fn blocks(&self, _: TagKey<BlockKey>) -> TagMembers<BlockKey> {
        TagMembers::Unavailable
    }
}

#[cfg(test)]
#[path = "native_worldgen_survive/tests.rs"]
mod tests;
