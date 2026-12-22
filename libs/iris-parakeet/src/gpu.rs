//! Just enough Vulkan to run compute shaders on the first GPU that can do half precision.
//!
//! Vulkan is loaded at run time, so a program that links this still starts on a machine without
//! it. Everything runs on one queue from one thread; [`Gpu::run`] waits by sleeping, not by
//! spinning.

use ash::vk;
use std::ffi::CStr;

pub type Result<T> = std::result::Result<T, String>;

/// Largest number of buffers one shader binds.
const BINDINGS: u32 = 6;
/// Descriptor sets the pool has room for.
const SETS: u32 = 1024;
/// Bytes of immediate data every pipeline takes.
const IMMEDIATE: u32 = 16;
/// A submission that takes longer than this has hung.
const TIMEOUT_NS: u64 = 10_000_000_000;

fn failed(what: &str) -> impl Fn(vk::Result) -> String + '_ {
    move |e| format!("Vulkan: {what}: {e}")
}

/// A queue with what is needed to submit work to it, one submission at a time.
pub struct Lane {
    device: ash::Device,
    queue: vk::Queue,
    /// One for every job of the longest submission so far.
    commands: Vec<vk::CommandBuffer>,
    command_pool: vk::CommandPool,
    fence: vk::Fence,
    pipeline_layout: vk::PipelineLayout,
}

/// An open device.
pub struct Gpu {
    _entry: ash::Entry,
    instance: ash::Instance,
    device: ash::Device,
    /// The queue for the real work; `None` only while the device is being closed.
    lane: Option<Lane>,
    family: u32,
    queues: u32,
    set_layout: vk::DescriptorSetLayout,
    pipeline_layout: vk::PipelineLayout,
    sets: vk::DescriptorPool,
    memory: vk::PhysicalDeviceMemoryProperties,
    /// Length of a tick of the GPU's clock.
    tick_ns: f64,
    /// Most bytes one binding can cover.
    most: u64,
    name: String,
    /// Buffers and pipelines, destroyed with the device.
    buffers: Vec<(vk::Buffer, vk::DeviceMemory)>,
    pipelines: Vec<vk::Pipeline>,
}

/// A mapped storage buffer; it lives as long as its [`Gpu`].
#[derive(Clone, Copy)]
pub struct Buffer {
    raw: vk::Buffer,
    ptr: *mut u8,
    len: usize,
}

/// A compiled shader.
#[derive(Clone, Copy)]
pub struct Shader(vk::Pipeline);

/// The buffers of one dispatch.
#[derive(Clone, Copy)]
pub struct Bindings(vk::DescriptorSet);

/// One dispatch: shader, buffers, immediate data and the number of workgroups.
#[derive(Clone, Copy)]
pub struct Dispatch {
    pub shader: Shader,
    pub bindings: Bindings,
    pub immediate: [u32; 4],
    pub groups: [u32; 3],
}

impl Gpu {
    pub fn open() -> Result<Self> {
        // SAFETY: loads the system's Vulkan loader, whose library initialiser is trusted.
        let entry = unsafe { ash::Entry::load() }.map_err(|e| format!("no Vulkan: {e}"))?;
        let app = vk::ApplicationInfo::default().api_version(vk::API_VERSION_1_2);
        let info = vk::InstanceCreateInfo::default().application_info(&app);
        // SAFETY: the create info is valid and has no extensions or layers.
        let instance = unsafe { entry.create_instance(&info, None) }
            .map_err(failed("cannot create an instance"))?;
        match open_device(&instance) {
            Ok(found) => Self::finish(entry, instance, found),
            Err(e) => {
                // SAFETY: nothing was created from the instance.
                unsafe { instance.destroy_instance(None) };
                Err(e)
            }
        }
    }

    fn finish(entry: ash::Entry, instance: ash::Instance, found: Found) -> Result<Self> {
        let Found {
            physical,
            family,
            queues,
            device,
            name,
        } = found;
        let binding = |i| {
            vk::DescriptorSetLayoutBinding::default()
                .binding(i)
                .descriptor_type(vk::DescriptorType::STORAGE_BUFFER)
                .descriptor_count(1)
                .stage_flags(vk::ShaderStageFlags::COMPUTE)
        };
        let all: Vec<_> = (0..BINDINGS).map(binding).collect();
        let set_info = vk::DescriptorSetLayoutCreateInfo::default().bindings(&all);
        let immediate = [vk::PushConstantRange::default()
            .stage_flags(vk::ShaderStageFlags::COMPUTE)
            .size(IMMEDIATE)];
        let sizes = [vk::DescriptorPoolSize::default()
            .ty(vk::DescriptorType::STORAGE_BUFFER)
            .descriptor_count(SETS * BINDINGS)];
        let sets_info = vk::DescriptorPoolCreateInfo::default()
            .max_sets(SETS)
            .pool_sizes(&sizes);
        // SAFETY: plain object creation on a device that was just opened, with valid infos.
        unsafe {
            let limits = instance.get_physical_device_properties(physical).limits;
            let error = failed("cannot set up the device");
            let set_layout = device
                .create_descriptor_set_layout(&set_info, None)
                .map_err(&error)?;
            let layouts = [set_layout];
            let layout_info = vk::PipelineLayoutCreateInfo::default()
                .set_layouts(&layouts)
                .push_constant_ranges(&immediate);
            let pipeline_layout = device
                .create_pipeline_layout(&layout_info, None)
                .map_err(&error)?;
            Ok(Self {
                lane: Some(Lane::new(&device, family, 0, pipeline_layout)?),
                family,
                queues,
                set_layout,
                pipeline_layout,
                sets: device
                    .create_descriptor_pool(&sets_info, None)
                    .map_err(&error)?,
                memory: instance.get_physical_device_memory_properties(physical),
                tick_ns: f64::from(limits.timestamp_period),
                most: u64::from(limits.max_storage_buffer_range),
                name,
                buffers: Vec::new(),
                pipelines: Vec::new(),
                _entry: entry,
                instance,
                device,
            })
        }
    }

    /// The device's name.
    pub fn name(&self) -> &str {
        &self.name
    }

    /// A lane beside the one [`Gpu::run`] uses, if the device has a second queue. It must be
    /// dropped before the device is.
    pub fn second_lane(&self) -> Result<Option<Lane>> {
        if self.queues < 2 {
            return Ok(None);
        }
        Lane::new(&self.device, self.family, 1, self.pipeline_layout).map(Some)
    }

    /// A buffer of `len` bytes that both sides see, zeroed. With `cached`, reads by the CPU are
    /// fast too (for results); without it only writes are.
    pub fn buffer(&mut self, len: usize, cached: bool) -> Result<Buffer> {
        let error = failed("cannot make a buffer");
        let info = vk::BufferCreateInfo::default()
            .size(len as u64)
            .usage(vk::BufferUsageFlags::STORAGE_BUFFER);
        // SAFETY: the buffer is bound to fresh memory of the size and type it asks for; both
        // are recorded, so `drop` frees them. The mapping covers the whole allocation.
        unsafe {
            let raw = self.device.create_buffer(&info, None).map_err(&error)?;
            let needs = self.device.get_buffer_memory_requirements(raw);
            let kind = self.memory_type(needs.memory_type_bits, cached);
            let memory = vk::MemoryAllocateInfo::default()
                .allocation_size(needs.size)
                .memory_type_index(kind.ok_or("Vulkan: no memory both sides can use")?);
            let memory = match self.device.allocate_memory(&memory, None) {
                Ok(memory) => memory,
                Err(e) => {
                    self.device.destroy_buffer(raw, None);
                    return Err(error(e));
                }
            };
            self.buffers.push((raw, memory));
            self.device
                .bind_buffer_memory(raw, memory, 0)
                .map_err(&error)?;
            let whole = vk::WHOLE_SIZE;
            let ptr = self
                .device
                .map_memory(memory, 0, whole, vk::MemoryMapFlags::empty())
                .map_err(&error)?
                .cast::<u8>();
            ptr.write_bytes(0, len);
            Ok(Buffer { raw, ptr, len })
        }
    }

    fn memory_type(&self, allowed: u32, cached: bool) -> Option<u32> {
        use vk::MemoryPropertyFlags as F;
        let shared = F::HOST_VISIBLE | F::HOST_COHERENT;
        let wanted = if cached {
            [shared | F::HOST_CACHED, shared]
        } else {
            [shared | F::DEVICE_LOCAL, shared]
        };
        let types = self.memory.memory_types_as_slice();
        wanted.iter().find_map(|wanted| {
            types
                .iter()
                .enumerate()
                .position(|(i, t)| allowed & (1 << i) != 0 && t.property_flags.contains(*wanted))
                .map(|i| i as u32)
        })
    }

    /// A shader from SPIR-V whose entry point is `main`.
    pub fn shader(&mut self, spirv: &[u8]) -> Result<Shader> {
        let error = failed("cannot make a shader");
        let (words, _) = spirv.as_chunks::<4>();
        let code: Vec<u32> = words.iter().map(|w| u32::from_le_bytes(*w)).collect();
        let info = vk::ShaderModuleCreateInfo::default().code(&code);
        // SAFETY: the code comes from the shader compiler in `build.rs`; the module is only
        // needed until the pipeline exists.
        unsafe {
            let module = self
                .device
                .create_shader_module(&info, None)
                .map_err(&error)?;
            let stage = vk::PipelineShaderStageCreateInfo::default()
                .stage(vk::ShaderStageFlags::COMPUTE)
                .module(module)
                .name(c"main");
            let info = vk::ComputePipelineCreateInfo::default()
                .stage(stage)
                .layout(self.pipeline_layout);
            let made =
                self.device
                    .create_compute_pipelines(vk::PipelineCache::null(), &[info], None);
            self.device.destroy_shader_module(module, None);
            let pipeline = made.map_err(|(_, e)| error(e))?[0];
            self.pipelines.push(pipeline);
            Ok(Shader(pipeline))
        }
    }

    /// Bind parts of buffers, each given with its first byte, to the slots 0, 1, 2 and so on. A
    /// part reaches to the end of its buffer, or as far as the device lets a binding reach.
    pub fn bind(&mut self, parts: &[(Buffer, usize)]) -> Result<Bindings> {
        assert!(parts.len() <= BINDINGS as usize);
        let layouts = [self.set_layout];
        let info = vk::DescriptorSetAllocateInfo::default()
            .descriptor_pool(self.sets)
            .set_layouts(&layouts);
        // SAFETY: the pool outlives the set, and the buffers live as long as the device.
        unsafe {
            let set = self
                .device
                .allocate_descriptor_sets(&info)
                .map_err(failed("cannot bind buffers"))?[0];
            let ranges: Vec<_> = parts
                .iter()
                .map(|(buffer, from)| {
                    assert!(*from < buffer.len);
                    [vk::DescriptorBufferInfo::default()
                        .buffer(buffer.raw)
                        .offset(*from as u64)
                        .range(((buffer.len - from) as u64).min(self.most))]
                })
                .collect();
            let writes: Vec<_> = ranges
                .iter()
                .enumerate()
                .map(|(i, range)| {
                    vk::WriteDescriptorSet::default()
                        .dst_set(set)
                        .dst_binding(i as u32)
                        .descriptor_type(vk::DescriptorType::STORAGE_BUFFER)
                        .buffer_info(range)
                })
                .collect();
            self.device.update_descriptor_sets(&writes, &[]);
            Ok(Bindings(set))
        }
    }

    /// Run the dispatches one after the other, each seeing what the ones before it wrote, and
    /// wait for the last. Every slice of `jobs` is a job of its own for the GPU: the kernel
    /// resets a queue whose job runs for longer than it allows, two seconds by default.
    pub fn run(&mut self, jobs: &[&[Dispatch]]) -> Result<()> {
        self.lane()?.run(jobs)
    }

    fn lane(&mut self) -> Result<&mut Lane> {
        self.lane.as_mut().ok_or_else(|| "Vulkan: closed".into())
    }

    /// [`Gpu::run`] of one job, returning the milliseconds the GPU spent on each dispatch.
    pub fn run_timed(&mut self, work: &[Dispatch]) -> Result<Vec<f64>> {
        let error = failed("cannot time a shader");
        let count = work.len() as u32 + 1;
        let info = vk::QueryPoolCreateInfo::default()
            .query_type(vk::QueryType::TIMESTAMP)
            .query_count(count);
        // SAFETY: the pool lives until its results are read, after the GPU has finished.
        unsafe {
            let pool = self.device.create_query_pool(&info, None).map_err(&error)?;
            let done = self
                .lane()
                .and_then(|lane| lane.submit(&[work], Some(pool)));
            let mut ticks = vec![0u64; count as usize];
            let flags = vk::QueryResultFlags::TYPE_64;
            let read = self
                .device
                .get_query_pool_results(pool, 0, &mut ticks, flags);
            self.device.destroy_query_pool(pool, None);
            done?;
            read.map_err(&error)?;
            let ms = |pair: &[u64]| pair[1].wrapping_sub(pair[0]) as f64 * self.tick_ns / 1e6;
            Ok(ticks.windows(2).map(ms).collect())
        }
    }
}

impl Lane {
    fn new(
        device: &ash::Device,
        family: u32,
        index: u32,
        pipeline_layout: vk::PipelineLayout,
    ) -> Result<Self> {
        let error = failed("cannot set up a queue");
        let pool_info = vk::CommandPoolCreateInfo::default()
            .queue_family_index(family)
            .flags(vk::CommandPoolCreateFlags::RESET_COMMAND_BUFFER);
        // SAFETY: plain object creation for a queue the device was opened with.
        unsafe {
            let command_pool = device
                .create_command_pool(&pool_info, None)
                .map_err(&error)?;
            Ok(Self {
                queue: device.get_device_queue(family, index),
                commands: Vec::new(),
                command_pool,
                fence: device
                    .create_fence(&vk::FenceCreateInfo::default(), None)
                    .map_err(&error)?,
                pipeline_layout,
                device: device.clone(),
            })
        }
    }

    /// See [`Gpu::run`].
    pub fn run(&mut self, jobs: &[&[Dispatch]]) -> Result<()> {
        self.submit(jobs, None)
    }

    /// Have at least `count` command buffers.
    fn grow(&mut self, count: usize) -> Result<()> {
        let missing = count.saturating_sub(self.commands.len()) as u32;
        if missing > 0 {
            let info = vk::CommandBufferAllocateInfo::default()
                .command_pool(self.command_pool)
                .command_buffer_count(missing);
            // SAFETY: the pool belongs to this lane and outlives its buffers.
            let more = unsafe { self.device.allocate_command_buffers(&info) };
            self.commands
                .extend(more.map_err(failed("cannot make command buffers"))?);
        }
        Ok(())
    }

    fn submit(&mut self, jobs: &[&[Dispatch]], times: Option<vk::QueryPool>) -> Result<()> {
        let error = failed("cannot run a shader");
        self.grow(jobs.len())?;
        for (work, commands) in jobs.iter().zip(&self.commands) {
            self.record(work, *commands, times).map_err(&error)?;
        }
        let last = jobs.len().saturating_sub(1);
        // SAFETY: the command buffers were just recorded and are not in use, because every
        // submission is waited for.
        unsafe {
            for (at, commands) in self.commands[..jobs.len()].iter().enumerate() {
                let commands = [*commands];
                let submit = [vk::SubmitInfo::default().command_buffers(&commands)];
                let fence = if at == last {
                    self.fence
                } else {
                    vk::Fence::null()
                };
                self.device
                    .queue_submit(self.queue, &submit, fence)
                    .map_err(&error)?;
            }
            if !jobs.is_empty() {
                self.device
                    .wait_for_fences(&[self.fence], true, TIMEOUT_NS)
                    .map_err(failed("the GPU did not finish"))?;
                self.device.reset_fences(&[self.fence]).map_err(&error)?;
            }
        }
        Ok(())
    }

    /// Record one job. A barrier follows every dispatch, the last one too: the next job on this
    /// queue sees everything as well.
    fn record(
        &self,
        work: &[Dispatch],
        commands: vk::CommandBuffer,
        times: Option<vk::QueryPool>,
    ) -> std::result::Result<(), vk::Result> {
        let device = &self.device;
        let begin = vk::CommandBufferBeginInfo::default()
            .flags(vk::CommandBufferUsageFlags::ONE_TIME_SUBMIT);
        let barrier = [vk::MemoryBarrier::default()
            .src_access_mask(vk::AccessFlags::SHADER_WRITE)
            .dst_access_mask(vk::AccessFlags::SHADER_READ | vk::AccessFlags::SHADER_WRITE)];
        let to_host = [vk::MemoryBarrier::default()
            .src_access_mask(vk::AccessFlags::SHADER_WRITE)
            .dst_access_mask(vk::AccessFlags::HOST_READ)];
        let compute = vk::PipelineStageFlags::COMPUTE_SHADER;
        let none = vk::DependencyFlags::empty();
        // SAFETY: the command buffer is not in use (see `submit`); pipelines and sets belong to
        // this device.
        unsafe {
            device.begin_command_buffer(commands, &begin)?;
            let mut bound = vk::Pipeline::null();
            if let Some(pool) = times {
                device.cmd_reset_query_pool(commands, pool, 0, work.len() as u32 + 1);
                device.cmd_write_timestamp(commands, compute, pool, 0);
            }
            for (at, one) in work.iter().enumerate() {
                if bound != one.shader.0 {
                    bound = one.shader.0;
                    device.cmd_bind_pipeline(commands, vk::PipelineBindPoint::COMPUTE, bound);
                }
                device.cmd_bind_descriptor_sets(
                    commands,
                    vk::PipelineBindPoint::COMPUTE,
                    self.pipeline_layout,
                    0,
                    &[one.bindings.0],
                    &[],
                );
                let immediate = std::mem::transmute::<[u32; 4], [u8; 16]>(one.immediate);
                device.cmd_push_constants(
                    commands,
                    self.pipeline_layout,
                    vk::ShaderStageFlags::COMPUTE,
                    0,
                    &immediate,
                );
                let [x, y, z] = one.groups;
                device.cmd_dispatch(commands, x, y, z);
                device.cmd_pipeline_barrier(commands, compute, compute, none, &barrier, &[], &[]);
                if let Some(pool) = times {
                    device.cmd_write_timestamp(commands, compute, pool, at as u32 + 1);
                }
            }
            let host = vk::PipelineStageFlags::HOST;
            device.cmd_pipeline_barrier(commands, compute, host, none, &to_host, &[], &[]);
            device.end_command_buffer(commands)
        }
    }
}

impl Drop for Lane {
    fn drop(&mut self) {
        // SAFETY: every submission is waited for, so nothing is in use; a submission that
        // failed leaves a lost device, on which waiting returns at once.
        unsafe {
            let _ = self.device.queue_wait_idle(self.queue);
            self.device.destroy_fence(self.fence, None);
            self.device.destroy_command_pool(self.command_pool, None);
        }
    }
}

impl Drop for Gpu {
    fn drop(&mut self) {
        self.lane = None;
        // SAFETY: waits until nothing is in use, then destroys everything in reverse order.
        unsafe {
            let _ = self.device.device_wait_idle(); // a lost device is destroyed all the same
            for pipeline in &self.pipelines {
                self.device.destroy_pipeline(*pipeline, None);
            }
            for (buffer, memory) in &self.buffers {
                self.device.destroy_buffer(*buffer, None);
                self.device.free_memory(*memory, None);
            }
            self.device.destroy_descriptor_pool(self.sets, None);
            self.device
                .destroy_pipeline_layout(self.pipeline_layout, None);
            self.device
                .destroy_descriptor_set_layout(self.set_layout, None);
            self.device.destroy_device(None);
            self.instance.destroy_instance(None);
        }
    }
}

impl Buffer {
    /// The bytes, for the CPU. The GPU must not be running.
    pub fn bytes(&mut self) -> &mut [u8] {
        // SAFETY: mapped for `len` bytes for as long as the device lives; `Gpu::run` returns
        // only when the GPU is done, and everything happens on one thread.
        unsafe { std::slice::from_raw_parts_mut(self.ptr, self.len) }
    }

    /// The contents as `f32`.
    pub fn floats(&mut self) -> &mut [f32] {
        // SAFETY: as above; mappings are aligned to at least 64 bytes and any bits are an f32.
        unsafe { std::slice::from_raw_parts_mut(self.ptr.cast(), self.len / 4) }
    }

    /// The contents as raw half-precision numbers.
    #[cfg(test)]
    pub fn halves(&mut self) -> &mut [u16] {
        // SAFETY: as above.
        unsafe { std::slice::from_raw_parts_mut(self.ptr.cast(), self.len / 2) }
    }
}

/// A usable device.
struct Found {
    physical: vk::PhysicalDevice,
    family: u32,
    /// Queues that were opened: two when the family has them.
    queues: u32,
    device: ash::Device,
    name: String,
}

/// Open the first real GPU with half-precision arithmetic and storage, and with bytes, which the
/// weights are unpacked through.
fn open_device(instance: &ash::Instance) -> Result<Found> {
    // SAFETY: queries and device creation on a live instance with valid infos.
    unsafe {
        let error = failed("cannot open a device");
        for physical in instance.enumerate_physical_devices().map_err(&error)? {
            let about = instance.get_physical_device_properties(physical);
            let mut two = vk::PhysicalDeviceVulkan12Features::default();
            let mut one = vk::PhysicalDeviceVulkan11Features::default();
            let mut has = vk::PhysicalDeviceFeatures2::default()
                .push_next(&mut one)
                .push_next(&mut two);
            instance.get_physical_device_features2(physical, &mut has);
            // The shaders only keep half precision in storage buffers, but the compiler declares
            // the uniform kind as well.
            let able = two.shader_float16 != 0
                && two.shader_int8 != 0
                && one.storage_buffer16_bit_access != 0
                && one.uniform_and_storage_buffer16_bit_access != 0;
            // Vulkan in software is far slower than the CPU engine, but good for the tests.
            let software = about.device_type == vk::PhysicalDeviceType::CPU;
            if !able || (software && !cfg!(test)) {
                continue;
            }
            let families = instance.get_physical_device_queue_family_properties(physical);
            // A queue for compute alone does not hold up the desktop's drawing.
            let compute =
                |f: &&vk::QueueFamilyProperties| f.queue_flags.contains(vk::QueueFlags::COMPUTE);
            let alone = |f: &vk::QueueFamilyProperties| {
                compute(&f) && !f.queue_flags.contains(vk::QueueFlags::GRAPHICS)
            };
            let family = families
                .iter()
                .position(alone)
                .or_else(|| families.iter().position(|f| compute(&f)));
            let Some(family) = family.map(|f| f as u32) else {
                continue;
            };
            let queues = families[family as usize].queue_count.min(2);
            let queue = [vk::DeviceQueueCreateInfo::default()
                .queue_family_index(family)
                .queue_priorities(&[1.0, 0.0][..queues as usize])];
            let mut two = vk::PhysicalDeviceVulkan12Features::default()
                .shader_float16(true)
                .shader_int8(true);
            let mut one = vk::PhysicalDeviceVulkan11Features::default()
                .storage_buffer16_bit_access(true)
                .uniform_and_storage_buffer16_bit_access(true);
            let info = vk::DeviceCreateInfo::default()
                .queue_create_infos(&queue)
                .push_next(&mut one)
                .push_next(&mut two);
            let device = instance
                .create_device(physical, &info, None)
                .map_err(&error)?;
            let name = CStr::from_ptr(about.device_name.as_ptr());
            return Ok(Found {
                physical,
                family,
                queues,
                device,
                name: name.to_string_lossy().into_owned(),
            });
        }
    }
    Err("no GPU with half-precision compute".into())
}
