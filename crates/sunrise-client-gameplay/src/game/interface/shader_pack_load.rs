//! Unified off-frame shader pack loader state machine and frame-thread handoff.

#[path = "shader_pack_ids.rs"]
mod ids;

#[cfg(any(test, feature = "test-support"))]
pub use ids::ShaderPackLoadGate;

use self::ids::{
    LoadKey, LoadRevisions, LoadStage, LoadedPack, PackJob, PackLoadOutcome, PackLoadRequest,
    PackLoadWorker, finalize_loaded_hdr, lava_layers_from_sprites, log_installed_pack,
    log_loaded_pack, snapshot_pack_tags,
};
use super::Dim;
use super::native_shaders::{linear_frame_switch, refused_check, remember, remember_inputs};
use super::shader_packs::{WorldTags, active_pack, is_unsupported_name, picked_pack, served_hdr};
use std::sync::{Arc, atomic::Ordering};
use std::time::Instant;
use sunrise_client_render::gfx::{PreparedPackAtlases, Renderer};
use sunrise_shaders::Tonemap;

const MAX_STALE_RETRIES: u8 = 2;

#[derive(Default)]
pub(in crate::game) struct ShaderPackLoader {
    active: Option<PackJob>,
    worker: Option<PackLoadWorker>,
    generation: u64,
    revisions: LoadRevisions,
    remesh: bool,
    needs_metadata_clear: bool,
    #[cfg(any(test, feature = "test-support"))]
    next_gate: Option<ids::WorkerGate>,
    #[cfg(any(test, feature = "test-support"))]
    fail_next_spawn: bool,
}

impl ShaderPackLoader {
    pub(in crate::game) fn renderer_replaced(&mut self, renderer: Option<&mut Renderer>) {
        self.revisions.renderer_epoch = self.revisions.renderer_epoch.wrapping_add(1);
        self.cancel_all(renderer);
        self.needs_metadata_clear = true;
    }

    pub(in crate::game) fn resources_changed(&mut self, renderer: Option<&mut Renderer>) {
        self.revisions.resource = self.revisions.resource.wrapping_add(1);
        self.cancel_pending(renderer);
    }

    pub(in crate::game) fn world_changed(&mut self, renderer: Option<&mut Renderer>) {
        self.revisions.world = self.revisions.world.wrapping_add(1);
        self.cancel_pending(renderer);
    }

    pub(in crate::game) fn pick_changed(&mut self, renderer: Option<&mut Renderer>) {
        self.revisions.pick = self.revisions.pick.wrapping_add(1);
        self.cancel_pending(renderer);
    }

    pub(in crate::game) fn mods_changed(&mut self, renderer: Option<&mut Renderer>) {
        self.revisions.mods = self.revisions.mods.wrapping_add(1);
        self.cancel_pending(renderer);
    }

    pub(in crate::game) fn options_changed(&mut self, renderer: Option<&mut Renderer>) {
        self.revisions.options = self.revisions.options.wrapping_add(1);
        self.cancel_pending(renderer);
    }

    pub(in crate::game) fn pack_files_changed(&mut self, renderer: Option<&mut Renderer>) {
        self.revisions.pack_files = self.revisions.pack_files.wrapping_add(1);
        self.cancel_pending(renderer);
    }

    pub(in crate::game) fn is_loading(&self) -> bool {
        self.active.as_ref().is_some_and(|job| {
            matches!(
                job.stage,
                LoadStage::Loading { .. } | LoadStage::Building { .. }
            )
        })
    }

    pub(super) fn mark_remesh(&mut self) {
        self.remesh = true;
    }

    pub(super) fn take_remesh(&mut self) -> bool {
        std::mem::take(&mut self.remesh)
    }

    pub(super) fn cancel_all(&mut self, renderer: Option<&mut Renderer>) {
        self.active = None;
        self.cancel_work(renderer);
    }

    fn cancel_pending(&mut self, renderer: Option<&mut Renderer>) {
        if self.is_loading() {
            self.active = None;
        }
        self.cancel_work(renderer);
    }

    fn cancel_work(&mut self, renderer: Option<&mut Renderer>) {
        if let Some(worker) = &self.worker {
            worker.cancel.store(true, Ordering::Relaxed);
        }
        if let Some(renderer) = renderer {
            let _ = renderer.cancel_shader_pack_build();
        }
    }

    fn next_generation(&mut self) -> u64 {
        self.generation = self.generation.wrapping_add(1);
        self.generation
    }

    fn take_ready_worker(&mut self) -> Option<(PackLoadWorker, PackJob)> {
        let ready = self.active.as_ref().is_some_and(|job| {
            matches!(job.stage, LoadStage::Loading { .. })
                && self
                    .worker
                    .as_ref()
                    .is_some_and(|w| w.generation == job.generation && w.is_finished())
        });
        ready.then(|| {
            (
                self.worker.take().expect("ready worker"),
                self.active.take().expect("active loading job"),
            )
        })
    }

    fn spawn_queued(&mut self) -> Result<(), (String, i32, std::io::Error)> {
        if self.worker.is_some() {
            return Ok(());
        }
        let Some(job) = self.active.as_mut() else {
            return Ok(());
        };
        let LoadStage::Loading { request, .. } = &mut job.stage else {
            return Ok(());
        };
        let Some(request) = request.take() else {
            return Ok(());
        };
        match PackLoadWorker::spawn(
            *request,
            #[cfg(any(test, feature = "test-support"))]
            self.next_gate.take(),
            #[cfg(any(test, feature = "test-support"))]
            std::mem::take(&mut self.fail_next_spawn),
        ) {
            Ok(worker) => {
                self.worker = Some(worker);
                Ok(())
            }
            Err(error) => {
                let (name, dim) = (job.key.selected.clone(), job.key.dimension);
                job.stage = LoadStage::Finished;
                Err((name, dim, error))
            }
        }
    }

    fn discard_obsolete_worker(&mut self) {
        if self.worker.as_ref().is_some_and(|w| {
            w.is_finished()
                && self.active.as_ref().is_none_or(|job| {
                    job.generation != w.generation
                        || !matches!(job.stage, LoadStage::Loading { .. })
                })
        }) {
            self.worker = None;
        }
    }

    #[cfg(any(test, feature = "test-support"))]
    pub(super) fn block_next(&mut self, before_validate: bool) -> ShaderPackLoadGate {
        let (worker_gate, gate) = ShaderPackLoadGate::pair(before_validate);
        self.next_gate = Some(worker_gate);
        gate
    }

    #[cfg(any(test, feature = "test-support"))]
    pub(super) fn fail_next_spawn(&mut self) {
        self.fail_next_spawn = true;
    }

    #[cfg(any(test, feature = "test-support"))]
    pub(super) fn wait_for_load(&mut self) {
        if let Some(worker) = self.worker.as_mut() {
            worker.join_ready();
        }
        self.discard_obsolete_worker();
        if self.worker.is_none()
            && let Some(job) = self.active.as_mut()
            && let LoadStage::Loading { request, .. } = &mut job.stage
            && let Some(request) = request.take()
            && let Ok(mut worker) = PackLoadWorker::spawn(
                *request,
                self.next_gate.take(),
                std::mem::take(&mut self.fail_next_spawn),
            )
        {
            worker.join_ready();
            self.worker = Some(worker);
        }
    }
}

impl crate::game::ClientGame<'_> {
    fn served_hdr_for(&self, selected: &str) -> Option<Tonemap> {
        let renderer = self.client.renderer.0.as_deref()?;
        if !linear_frame_switch() || selected.is_empty() {
            return None;
        }
        let request = self.client.native_shaders.pick_hdr.borrow().kept(selected);
        served_hdr(
            true,
            (&renderer.pack_hdr_pick, renderer.pack_hdr),
            (selected, request),
        )
    }

    fn current_shader_load_key(
        &self,
        lp: &crate::game::ClientTurn,
        selected: &str,
        renderer: &Renderer,
    ) -> LoadKey {
        let loader = &self.client.native_shaders.translation;
        let dim = lp.common.lv.dim();
        let dimension = match dim {
            Dim::Overworld | Dim::Extra(_) => 0,
            Dim::Nether => -1,
            Dim::End => 1,
        };
        LoadKey {
            path: Self::shader_packs_dir().join(selected),
            selected: selected.to_owned(),
            dimension_id: dim.id(),
            dimension,
            iris_compat: self.client.settings.sunrise.iris_compat_of(selected),
            served_hdr: self.served_hdr_for(selected),
            linear_frame_switch: linear_frame_switch(),
            revisions: loader.revisions.clone(),
            pick_hdr_revision: self.client.native_shaders.pick_hdr.borrow().revision(),
            renderer_layout: renderer.shader_pack_input_layout(),
            registry: std::ptr::from_ref(self.common.pack.assets.registry) as usize,
            biomes: Arc::as_ptr(world_biomes!(self.common)) as usize,
            fluids_revision: sunrise_world::fluid::mod_fluid_revision(),
        }
    }

    pub(super) fn advance_shader_pack(&mut self, lp: &mut crate::game::ClientTurn) -> bool {
        if std::mem::take(&mut self.client.native_shaders.translation.needs_metadata_clear) {
            self.clear_published_shader_metadata(lp);
        }
        let selected = picked_pack(&self.client.settings).to_owned();
        let name_unsupported = is_unsupported_name(&selected);
        if name_unsupported {
            self.shader_pack_unsupported(lp, &selected);
        }
        let path = Self::shader_packs_dir().join(&selected);
        let file = path.file_name().unwrap_or_default().to_string_lossy();
        let enabled = !selected.is_empty()
            && !name_unsupported
            && !active_pack(&file, &self.client.settings.mods).is_empty();
        let was_picked = !self.client.native_shaders.picked.is_empty();
        if enabled {
            path.to_string_lossy()
                .as_ref()
                .clone_into(&mut self.client.native_shaders.picked);
        } else {
            self.client.native_shaders.picked.clear();
        }
        let key = self
            .client
            .renderer
            .0
            .as_deref()
            .filter(|_| enabled)
            .map(|renderer| self.current_shader_load_key(lp, &selected, renderer));
        let loader = &mut self.client.native_shaders.translation;
        let still_selected = loader
            .active
            .as_ref()
            .is_some_and(|job| key.as_ref() == Some(&job.key));
        let was_building = !still_selected
            && loader
                .active
                .as_ref()
                .is_some_and(|job| matches!(job.stage, LoadStage::Building { .. }));
        let had_active = loader.active.is_some();
        if !enabled {
            loader.cancel_all(self.client.renderer.0.as_deref_mut());
            loader.discard_obsolete_worker();
            if was_picked
                || had_active
                || self.client.pack_ids.is_some()
                || !self.client.native_shaders.running.is_empty()
            {
                self.drop_published_shader_pack(lp);
            }
            if let Some(r) = &self.client.renderer.0 {
                r.reap_pack_builds();
            }
            return false;
        }
        if !still_selected {
            loader.cancel_pending(self.client.renderer.0.as_deref_mut());
            if was_building {
                self.clear_published_shader_metadata(lp);
            }
        }
        self.client
            .native_shaders
            .translation
            .discard_obsolete_worker();
        if let Some(r) = &self.client.renderer.0 {
            r.reap_pack_builds();
        }
        if !sunrise_client::sprites::labpbr_maps() {
            sunrise_client::sprites::set_labpbr_maps(true);
            self.reload_packs(lp);
            return false;
        }
        if self.client.pack_reload.0.is_some() {
            return true;
        }
        let Some(key) = key else {
            return true;
        };
        if still_selected {
            self.poll_active_shader_load(lp);
        } else {
            self.queue_shader_pack_load(key, 0);
        }
        if let Err((name, dim, error)) = self.client.native_shaders.translation.spawn_queued() {
            log::error!("shader pack {name}: no thread to load it on: {error}");
            self.shader_pack_without_pack(lp, dim);
        }
        true
    }

    fn queue_shader_pack_load(&mut self, key: LoadKey, stale_retries: u8) {
        let Some(renderer) = self.client.renderer.0.as_deref() else {
            return;
        };
        let (atlases, gpu) = renderer.prepare_pack_atlases();
        let lava_layers = lava_layers_from_sprites(&self.client.client_pack.render.sprite_layers);
        let items = self
            .common
            .server_items
            .as_deref()
            .or_else(|| self.client.remote.as_ref()?.tags.as_ref())
            .unwrap_or_else(|| self.common.res.items());
        let (tags, bound) = snapshot_pack_tags(
            self.client.remote.as_ref(),
            self.common.server_items.as_ref(),
            items,
        );
        let biomes = world_biomes!(self.common)
            .list
            .iter()
            .map(|b| b.name.clone())
            .collect();
        let loader = &mut self.client.native_shaders.translation;
        let generation = loader.next_generation();
        let request = PackLoadRequest {
            generation,
            key: key.clone(),
            shader_packs_dir: Self::shader_packs_dir(),
            known_refused: refused_check(&key.path, key.iris_compat),
            gpu,
            lava_layers,
            biomes,
            registry: self.common.pack.assets.registry,
            facts: self.common.res.shared_facts(),
            resources: self.common.pack.source.clone(),
            fluids: sunrise_world::fluid::mod_fluids(),
            tags,
        };
        loader.active = Some(PackJob {
            generation,
            key,
            started: Instant::now(),
            stale_retries,
            stage: LoadStage::Loading {
                request: Some(Box::new(request)),
                atlases: Some(atlases),
                bound: Some(bound),
            },
        });
    }

    fn poll_active_shader_load(&mut self, lp: &mut crate::game::ClientTurn) {
        let build_ready = self
            .client
            .native_shaders
            .translation
            .active
            .as_ref()
            .is_some_and(|job| matches!(job.stage, LoadStage::Building { .. }))
            && self
                .client
                .renderer
                .0
                .as_deref()
                .is_some_and(Renderer::shader_pack_build_ready);
        if build_ready {
            self.settle_gpu_build(lp);
            return;
        }
        let Some((worker, mut job)) = self.client.native_shaders.translation.take_ready_worker()
        else {
            return;
        };
        let LoadStage::Loading { atlases, bound, .. } =
            std::mem::replace(&mut job.stage, LoadStage::Finished)
        else {
            unreachable!("ready worker belongs to a loading job");
        };
        let reply = worker.finish();
        if reply
            .as_ref()
            .is_some_and(|r| r.generation != job.generation || r.key != job.key)
        {
            return;
        }
        match reply.map(|r| r.outcome) {
            Some(PackLoadOutcome::Loaded(loaded)) => {
                self.handoff_loaded_pack(
                    lp,
                    job,
                    *loaded,
                    atlases.expect("staged atlases"),
                    bound.expect("staged tag binding"),
                );
                return;
            }
            Some(PackLoadOutcome::Unsupported) => {
                self.shader_pack_unsupported(lp, &job.key.selected);
                self.shader_pack_without_pack(lp, job.key.dimension);
            }
            Some(PackLoadOutcome::RefusedCached) => {
                self.shader_pack_without_pack(lp, job.key.dimension);
            }
            Some(PackLoadOutcome::OpenFailed { error, stamp }) => {
                log::warn!("shader pack {}: {error}", job.key.selected);
                remember(&job.key.path, stamp, job.key.iris_compat, false);
                self.shader_pack_without_pack(lp, job.key.dimension);
            }
            Some(PackLoadOutcome::Panicked { error, stamp }) => {
                remember(&job.key.path, stamp, job.key.iris_compat, false);
                self.shader_pack_failed_recorded(lp, &job.key.selected, job.key.dimension, &error);
            }
            Some(PackLoadOutcome::StaleFiles) if job.stale_retries < MAX_STALE_RETRIES => {
                log::info!(
                    "shader pack {}: files changed during load, retrying ({}/{MAX_STALE_RETRIES})",
                    job.key.selected,
                    job.stale_retries + 1
                );
                self.queue_shader_pack_load(job.key, job.stale_retries + 1);
                return;
            }
            Some(PackLoadOutcome::StaleFiles) => {
                log::warn!(
                    "shader pack {}: files kept changing during load; stopping",
                    job.key.selected
                );
                self.shader_pack_without_pack(lp, job.key.dimension);
            }
            Some(PackLoadOutcome::Cancelled) => return,
            None => {
                self.shader_pack_failed_recorded(
                    lp,
                    &job.key.selected,
                    job.key.dimension,
                    "loading thread ended without a reply",
                );
            }
        }
        self.client.native_shaders.translation.active = Some(job);
    }

    fn handoff_loaded_pack(
        &mut self,
        lp: &mut crate::game::ClientTurn,
        mut job: PackJob,
        mut loaded: LoadedPack,
        atlases: PreparedPackAtlases,
        bound: WorldTags,
    ) {
        let name = job.key.selected.clone();
        let ns = &mut self.client.native_shaders;
        ns.identity_build = Some((job.key.iris_compat, loaded.identity_used));
        ns.identity_seen = Some(loaded.identity_used);
        ns.identity_recheck = false;
        if let Some((hdr, notes)) = loaded.frame_hdr.take()
            && ns
                .pick_hdr
                .get_mut()
                .seed(&name, job.key.iris_compat, hdr, notes)
        {
            let _ = self.reconcile_shader_pack_frame(lp);
            if self
                .client
                .native_shaders
                .translation
                .revisions
                .renderer_epoch
                != job.key.revisions.renderer_epoch
                || self.served_hdr_for(&name) != job.key.served_hdr
            {
                return;
            }
        }
        finalize_loaded_hdr(
            self.client.native_shaders.pick_hdr.get_mut(),
            job.key.served_hdr,
            &mut loaded,
        );
        #[cfg(test)]
        if let Some(r) = &mut self.client.renderer.0 {
            r.test_hooks.loaded_log.clone_from(&loaded.properties_log);
        }
        let table = loaded.ids.terrain_states.clone();
        log_loaded_pack(&name, &loaded, &table);
        let pack_ids = loaded.ids.into_pack_ids(&name, bound);
        let separate_ao = pack_ids.separate_ao;
        let Some(renderer) = self.client.renderer.0.as_mut() else {
            return;
        };
        renderer.refresh_prepared_pack_atlases(&atlases);
        renderer.apply_prepared_shader_pack(
            atlases,
            separate_ao,
            loaded.lava_layers,
            loaded.terrain_bindings,
            loaded.terrain_draws,
        );
        self.client.native_shaders.running.clear();
        renderer.load_shader_pack(job.key.dimension, loaded.post, table, name, job.started);
        if !renderer.shader_pack_build_pending() {
            self.client.pack_ids = None;
            self.set_translucent_layers(lp, Vec::new());
            job.stage = LoadStage::Finished;
            self.client.native_shaders.translation.active = Some(job);
            return;
        }
        job.key.renderer_layout = renderer.shader_pack_input_layout();
        let build_ready = renderer.shader_pack_build_ready();
        self.client.pack_ids = Some(pack_ids);
        self.sync_pack_ids();
        self.set_translucent_layers(lp, Vec::new());
        let loader = &mut self.client.native_shaders.translation;
        loader.mark_remesh();
        job.stage = LoadStage::Building {
            inputs: loaded.tracked,
        };
        loader.active = Some(job);
        if build_ready {
            self.settle_gpu_build(lp);
        }
    }

    fn settle_gpu_build(&mut self, lp: &mut crate::game::ClientTurn) {
        let mut job = self
            .client
            .native_shaders
            .translation
            .active
            .take()
            .expect("building shader pack job");
        let LoadStage::Building { inputs } = std::mem::replace(&mut job.stage, LoadStage::Finished)
        else {
            unreachable!("settle_gpu_build requires LoadStage::Building");
        };
        let poll = self
            .client
            .renderer
            .0
            .as_mut()
            .and_then(|r| r.poll_shader_pack_unless(false));
        if let Some((dimension, name, started, report)) = poll {
            match report {
                Ok(Some((programs, notes))) => {
                    remember_inputs(&job.key.path, inputs, job.key.iris_compat, true);
                    self.client.native_shaders.running =
                        job.key.path.to_string_lossy().into_owned();
                    job.stage = LoadStage::Installed;
                    let running = self
                        .client
                        .renderer
                        .0
                        .as_deref()
                        .and_then(Renderer::running_shader_pack);
                    log_installed_pack(&name, &programs, &notes, started, running);
                }
                Ok(None) => {
                    remember_inputs(&job.key.path, inputs, job.key.iris_compat, false);
                    self.shader_pack_without_pack(lp, dimension);
                }
                Err(refused) if refused.is_cancelled() => {
                    self.shader_pack_without_pack(lp, dimension);
                }
                Err(refused) => {
                    for note in refused.notes {
                        log::warn!("shader pack {name}: {note}");
                    }
                    remember_inputs(&job.key.path, inputs, job.key.iris_compat, false);
                    self.shader_pack_failed_recorded(lp, &name, dimension, &refused.reason);
                }
            }
        }
        self.client.native_shaders.translation.active = Some(job);
    }
    #[cfg(any(test, feature = "test-support"))]
    pub(super) fn requested_shader_pack_running(&self, lp: &crate::game::ClientTurn) -> bool {
        let selected = picked_pack(&self.client.settings);
        if selected.is_empty() || is_unsupported_name(selected) {
            return false;
        }
        let path = Self::shader_packs_dir().join(selected);
        let file = path.file_name().unwrap_or_default().to_string_lossy();
        if active_pack(&file, &self.client.settings.mods).is_empty() {
            return false;
        }
        let Some(renderer) = self.client.renderer.0.as_deref() else {
            return false;
        };
        let loader = &self.client.native_shaders.translation;
        if loader.is_loading()
            || renderer.shader_pack_build_pending()
            || renderer.shader_pack_kind() != Some("iris")
        {
            return false;
        }
        let expected = self.current_shader_load_key(lp, selected, renderer);
        loader
            .active
            .as_ref()
            .is_some_and(|job| matches!(job.stage, LoadStage::Installed) && job.key == expected)
            && self.client.native_shaders.running == expected.path.to_string_lossy()
    }
}
