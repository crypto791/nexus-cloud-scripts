--[[
    Freeware - The best open source Blox Fruits script.
    Made with love by freakxnil <3
    Free to use under the MIT license.
]]

local players = game:GetService("Players")
local replicated_storage = game:GetService("ReplicatedStorage")
local run_service = game:GetService("RunService")
local virtual_input_manager = game:GetService("VirtualInputManager")

local seas = {
	[2753915549] = true,
	[85211729168715] = true,
	[4442272183] = true,
	[79091703265657] = true,
	[7449423635] = true,
	[100117331123089] = true,
}

if not seas[game.PlaceId] then
	return
end

local env = getgenv()
if env.__free_ware_loaded then
	return
end
env.__free_ware_loaded = true

repeat
	task.wait()
until game:IsLoaded()

local local_player = players.LocalPlayer
if not local_player then
	players:GetPropertyChangedSignal("LocalPlayer"):Wait()
	local_player = players.LocalPlayer
end

local player_data = local_player:WaitForChild("Data", 15)
local player_level = player_data and player_data:WaitForChild("Level", 15)
if not player_level then
	warn("[Free Ware] player data not found")
	env.__free_ware_loaded = nil
	return
end

local comm_f = replicated_storage:WaitForChild("Remotes"):WaitForChild("CommF_")
local quests
local guide_module
local combat_util
local register_attack
local register_hit

local modules_loaded, modules_error = pcall(function()
	quests = require(replicated_storage:WaitForChild("Quests"))
	guide_module = require(replicated_storage:WaitForChild("GuideModule"))
	combat_util = require(replicated_storage:WaitForChild("Modules"):WaitForChild("CombatUtil"))
	local net = require(replicated_storage:WaitForChild("Modules"):WaitForChild("Net"))
	register_attack = replicated_storage.Modules.Net:WaitForChild("RE/RegisterAttack")
	local hit_ok, hit_remote = pcall(net.RemoteEvent, net, "RegisterHit", true)
	if hit_ok and hit_remote then
		register_hit = hit_remote
	else
		register_hit = replicated_storage.Modules.Net:WaitForChild("RE/RegisterHit", 5)
	end
	assert(register_hit, "RegisterHit remote not found")
end)

if not modules_loaded then
	warn("[Free Ware] failed to load game modules: " .. tostring(modules_error))
	env.__free_ware_loaded = nil
	return
end

local fluent
local save_manager
local interface_manager
local fluent_loaded, fluent_error = pcall(function()
	fluent = loadstring(game:HttpGet("https://github.com/dawid-scripts/Fluent/releases/latest/download/main.lua"))()
	save_manager = loadstring(game:HttpGet("https://raw.githubusercontent.com/dawid-scripts/Fluent/master/Addons/SaveManager.lua"))()
	interface_manager = loadstring(game:HttpGet("https://raw.githubusercontent.com/dawid-scripts/Fluent/master/Addons/InterfaceManager.lua"))()
end)
if not fluent_loaded then
	warn("[Free Ware] failed to load UI library: " .. tostring(fluent_error))
	env.__free_ware_loaded = nil
	return
end

local running = true
local connections = {}
local tracking_connections = {}
local threads = {}

local function connect(signal, callback)
	local connection = signal:Connect(callback)
	table.insert(connections, connection)
	return connection
end

local function spawn_thread(callback)
	local thread = task.spawn(callback)
	table.insert(threads, thread)
	return thread
end

local weak_keys = { __mode = "k" }
local EMPTY = {}

local config = {
	weapon = "Melee",
	auto_farm = false,
	auto_buso = true,
	bring_mob = true,
	bring_distance = 100,
	farm_height = 20,
	tween_speed = 300,
	auto_stats = false,
	selected_stats = { "Melee" },
	stat_amount = 1,
}

local stat_order = { "Melee", "Defense", "Sword", "Gun", "Demon Fruit" }
local stat_index = 1

local redeem_codes = {
	"EASTEREXP",
	"BANEXPLOIT",
	"NOMOREHACKS",
	"WildDares",
	"BossBuild",
	"GetPranked",
	"EARN_FRUITS",
	"Sub2UncleKizaru",
	"FIGHT4FRUIT",
	"kittgaming",
	"TRIPLEABUSE",
	"Sub2CaptainMaui",
	"Sub2Fer999",
	"Enyu_is_Pro",
	"Magicbus",
	"JCWK",
	"Starcodeheo",
	"Bluxxy",
	"SUB2GAMERROBOT_EXP1",
	"Sub2NoobMaster123",
	"Sub2Daigrock",
	"Axiore",
	"TantaiGaming",
	"StrawHatMaine",
	"Sub2OfficialNoobie",
	"TheGreatAce",
	"SEATROLLIN",
	"24NOADMIN",
	"ADMIN_TROLL",
	"NEWTROLL",
	"SECRET_ADMIN",
	"staffbattle",
	"NOEXPLOIT",
	"NOOB2ADMIN",
	"CODESLIDE",
	"fruitconcepts",
}
local redeeming_codes = false

local window
local ui_ready = false

local save_token = 0
local function save_ui_config()
	if not ui_ready or not save_manager then
		return
	end
	save_token = save_token + 1
	local token = save_token
	task.delay(0.5, function()
		if running and token == save_token then
			pcall(save_manager.Save, save_manager, "Default")
		end
	end)
end

local original_collision = {}
local character_parts = {}
local tracked_character

local function get_character()
	local character = local_player.Character
	if not character then
		return nil
	end
	local humanoid = character:FindFirstChildOfClass("Humanoid")
	local root = character:FindFirstChild("HumanoidRootPart")
	if not humanoid or not root or humanoid.Health <= 0 then
		return nil
	end
	return character, humanoid, root
end

local function restore_collisions()
	for part, can_collide in pairs(original_collision) do
		if part.Parent then
			part.CanCollide = can_collide
		end
	end
	table.clear(original_collision)
end

local function track_character(character)
	if not character or tracked_character == character then
		return
	end
	tracked_character = character
	for _, connection in ipairs(tracking_connections) do
		connection:Disconnect()
	end
	table.clear(tracking_connections)
	table.clear(character_parts)

	for _, descendant in ipairs(character:GetDescendants()) do
		if descendant:IsA("BasePart") then
			character_parts[descendant] = true
		end
	end
	table.insert(
		tracking_connections,
		character.DescendantAdded:Connect(function(descendant)
			if descendant:IsA("BasePart") then
				character_parts[descendant] = true
			end
		end)
	)
	table.insert(
		tracking_connections,
		character.DescendantRemoving:Connect(function(descendant)
			character_parts[descendant] = nil
		end)
	)
end

connect(run_service.Stepped, function()
	if not config.auto_farm then
		return
	end
	local character = local_player.Character
	if not character then
		return
	end
	if tracked_character ~= character then
		track_character(character)
	end
	for part in pairs(character_parts) do
		if part.CanCollide then
			if original_collision[part] == nil then
				original_collision[part] = true
			end
			part.CanCollide = false
		end
	end
end)

local movement_state = {
	thread = nil,
	root = nil,
	goal = nil,
}
local character_speed = {
	cap = 1000,
	next_raise = 0,
}
local last_move_time = 0
local last_move_goal
local movement_last_call = 0

local function clear_movement_state(thread)
	if not thread or movement_state.thread == thread then
		movement_state.thread = nil
		movement_state.root = nil
		movement_state.goal = nil
	end
end

local function cancel_movement()
	local thread = movement_state.thread
	clear_movement_state()
	if thread and coroutine.status(thread) == "suspended" then
		pcall(coroutine.close, thread)
	end
end

local function stop_movement()
	cancel_movement()
	local character = local_player.Character
	local root = character and character:FindFirstChild("HumanoidRootPart")
	local humanoid = character and character:FindFirstChildOfClass("Humanoid")
	local float_force = root and root:FindFirstChild("FloatForce")
	if float_force then
		float_force:Destroy()
	end
	if humanoid then
		humanoid.PlatformStand = false
	end
	restore_collisions()
end

local function ensure_float_force(root)
	if root:FindFirstChild("FloatForce") then
		return
	end
	local float_force = Instance.new("BodyVelocity")
	float_force.Name = "FloatForce"
	float_force.Velocity = Vector3.zero
	float_force.MaxForce = Vector3.new(100000, 100000, 100000)
	float_force.P = 10000
	float_force.Parent = root
end

local function start_movement(character, root, goal)
	local requested_speed = math.max(tonumber(config.tween_speed) or 300, 1)
	local target_epsilon = 2.5
	local thread

	thread = coroutine.create(function()
		local start_position = root.Position
		local target_position = goal.Position
		local remaining = (target_position - start_position).Magnitude
		local last_progress_distance = math.huge
		local last_progress_time = os.clock()
		local healthy = true
		local previous_position
		local previous_distance

		while movement_state.thread == thread do
			local current_character = local_player.Character
			local humanoid = current_character and current_character:FindFirstChildOfClass("Humanoid")
			if
				current_character ~= character
				or root.Parent ~= current_character
				or not humanoid
				or humanoid.Health <= 0
				or root.Anchored
				or remaining <= target_epsilon
			then
				break
			end

			local delta_time = run_service.Heartbeat:Wait()
			local current_position = root.Position
			local current_distance = (target_position - current_position).Magnitude
			local now = os.clock()

			if current_distance < last_progress_distance - 5 then
				last_progress_distance = current_distance
				last_progress_time = now
			elseif now - last_progress_time > 2.5 then
				healthy = false
			end

			if
				healthy
				and previous_position
				and previous_distance
				and current_distance > previous_distance + 40
			then
				character_speed.cap = math.max(character_speed.cap * 0.7, 40)
				character_speed.next_raise = now + 3
				start_position = current_position
			elseif healthy and previous_position and (current_position - previous_position).Magnitude > 40 then
				start_position = current_position
			end

			local direction = target_position - start_position
			local direction_distance = direction.Magnitude
			local max_step = math.min(math.min(requested_speed, character_speed.cap) * delta_time, 18)

			if direction_distance > max_step and now >= character_speed.next_raise then
				character_speed.cap = math.min(character_speed.cap * 1.08, requested_speed)
				character_speed.next_raise = now + 1.5
			end

			if direction_distance <= max_step or direction_distance <= 0.05 then
				start_position = target_position
			else
				start_position = start_position + direction / direction_distance * max_step
			end

			remaining = (target_position - start_position).Magnitude
			root.CFrame = CFrame.new(start_position)
			root.AssemblyLinearVelocity = Vector3.zero
			root.AssemblyAngularVelocity = Vector3.zero
			previous_position = start_position
			previous_distance = current_distance
		end

		if
			movement_state.thread == thread
			and root.Parent == local_player.Character
			and (target_position - root.Position).Magnitude <= target_epsilon
		then
			root.CFrame = goal
			root.AssemblyLinearVelocity = Vector3.zero
			root.AssemblyAngularVelocity = Vector3.zero
		end
		clear_movement_state(thread)
	end)

	movement_state.thread = thread
	movement_state.root = root
	movement_state.goal = goal
	local resumed = coroutine.resume(thread)
	if not resumed then
		clear_movement_state(thread)
	end
end

local function move_to(goal, near_distance)
	local character, humanoid, root = get_character()
	if not root then
		return false
	end
	movement_last_call = os.clock()

	if humanoid.Sit then
		stop_movement()
		task.wait(0.1)
		virtual_input_manager:SendKeyEvent(true, "Space", false, game)
		task.wait()
		virtual_input_manager:SendKeyEvent(false, "Space", false, game)
		task.wait(0.1)
		local effects = root:FindFirstChild("EffectsSY")
		if effects then
			effects:Destroy()
		end
		humanoid.Jump = true
		task.wait(0.1)
		root.CFrame = root.CFrame * CFrame.new(0, 10, 0)
		return false
	end

	if root.Position.Y < -60 and root.Position.Y > -100 then
		root.CFrame = root.CFrame * CFrame.new(0, 20, 0)
	end

	ensure_float_force(root)
	root.AssemblyLinearVelocity = Vector3.zero
	root.AssemblyAngularVelocity = Vector3.zero

	local distance = (goal.Position - root.Position).Magnitude
	if distance <= (near_distance or 150) then
		cancel_movement()
		root.CFrame = goal
		return true
	end

	local now = os.clock()
	if now - last_move_time < 1 and goal == last_move_goal then
		return false
	end
	last_move_time = now
	last_move_goal = goal

	cancel_movement()
	start_movement(character, root, goal)
	return false
end

local function apply_simulation_radius()
	if type(sethiddenproperty) == "function" then
		pcall(sethiddenproperty, local_player, "SimulationRadius", 5000)
	end
end

apply_simulation_radius()
track_character(local_player.Character)

connect(local_player.CharacterAdded, function(character)
	stop_movement()
	table.clear(original_collision)
	track_character(character)
	apply_simulation_radius()
end)

spawn_thread(function()
	while running do
		local character = local_player.Character
		local root = character and character:FindFirstChild("HumanoidRootPart")
		if root and root:FindFirstChild("FloatForce") and not movement_state.thread then
			if not config.auto_farm or os.clock() - movement_last_call > 2 then
				stop_movement()
			end
		end
		task.wait(0.25)
	end
end)

local ignored_quests = {
	BartiloQuest = true,
	Trainees = true,
	MarineQuest = true,
	CitizenQuest = true,
}

local cached_quest_window

local function get_quest_window()
	if cached_quest_window and cached_quest_window:IsDescendantOf(game) then
		return cached_quest_window
	end
	cached_quest_window = nil

	local player_gui = local_player:FindFirstChild("PlayerGui")
	local hud_root = player_gui and player_gui:FindFirstChild("HUDRoot")
	local hud = hud_root and hud_root:FindFirstChild("Root")
	local hud_overlay = hud and hud:FindFirstChild("HUD")
	local safe_area = hud_overlay and hud_overlay:FindFirstChild("CoreSafeArea")
	cached_quest_window = safe_area and safe_area:FindFirstChild("QuestWindow")
	return cached_quest_window
end

local function get_quest_title()
	local quest_window = get_quest_window()
	if not quest_window or not quest_window.Visible then
		return nil
	end
	local title = quest_window:FindFirstChild("Title_1")
	if title and title:IsA("TextLabel") and title.Text ~= "" then
		return title.Text
	end
	return nil
end

local mob_index
local function build_mob_index()
	mob_index = {}
	for _, quest_group in pairs(quests) do
		if type(quest_group) == "table" then
			for _, quest in pairs(quest_group) do
				if type(quest) == "table" and quest.Task then
					for mob in pairs(quest.Task) do
						table.insert(mob_index, { lowered = tostring(mob):lower(), mob = mob })
					end
				end
			end
		end
	end
end

local quest_mob_cache = {}

local function get_current_quest_mob()
	local quest_title = get_quest_title()
	if quest_title then
		local cached = quest_mob_cache[quest_title]
		if cached == nil then
			if not mob_index then
				build_mob_index()
			end
			local lowered_title = quest_title:lower()
			local matched_mob
			local matched_length = 0
			for _, entry in ipairs(mob_index) do
				local lowered_mob = entry.lowered
				if #lowered_mob > matched_length and lowered_title:find(lowered_mob, 1, true) then
					matched_mob = entry.mob
					matched_length = #lowered_mob
				end
			end
			cached = matched_mob or false
			quest_mob_cache[quest_title] = cached
		end
		if cached then
			return cached
		end
	end

	local data = guide_module.Data
	local quest_data = data and data.QuestData
	local quest_task = quest_data and quest_data.Task
	if type(quest_task) == "table" then
		local mob = next(quest_task)
		return mob
	end
	return nil
end

local function compute_best_level_quest(npc_list, level, current_mob)
	local best
	local best_level = -1

	for _, npc in pairs(npc_list) do
		local quest_name = npc.InternalQuestName
		local quest_group = quest_name and quests[quest_name]
		if quest_group and not ignored_quests[quest_name] then
			for id, required_level in pairs(npc.Levels) do
				local quest = quest_group[id]
				if quest and quest.Task and required_level <= level and required_level >= best_level then
					local mob, count = next(quest.Task)
					if mob and type(count) == "number" and count > 1 then
						local position = npc.Position
						if typeof(position) == "CFrame" then
							position = position.Position
						end
						best = {
							mob = mob,
							quest_name = quest_name,
							id = id,
							position = position,
						}

						if current_mob == mob and type(id) == "number" and id > 1 then
							local previous = quest_group[id - 1]
							if previous and previous.Task then
								for previous_mob, previous_count in pairs(previous.Task) do
									if previous_mob ~= mob and previous_count > 1 then
										best.mob = previous_mob
										best.id = id - 1
										break
									end
								end
							end
						end
						best_level = required_level
					end
				end
			end
		end
	end

	if best and not best.position then
		return nil
	end
	return best
end

local best_quest_cache = { valid = false, level = nil, mob = nil, result = nil }

local function get_best_level_quest()
	local data = guide_module.Data
	local npc_list = data and data.NPCList
	if type(npc_list) ~= "table" then
		return nil
	end

	local level = player_level.Value
	local current_mob = get_current_quest_mob()
	if best_quest_cache.valid and best_quest_cache.level == level and best_quest_cache.mob == current_mob then
		return best_quest_cache.result
	end

	local result = compute_best_level_quest(npc_list, level, current_mob)
	best_quest_cache.valid = true
	best_quest_cache.level = level
	best_quest_cache.mob = current_mob
	best_quest_cache.result = result
	return result
end

local function read_text(instance)
	if not instance then
		return nil
	end
	if instance:IsA("TextLabel") or instance:IsA("TextButton") or instance:IsA("TextBox") then
		return instance.Text ~= "" and instance.Text or nil
	end
	for _, descendant in ipairs(instance:GetDescendants()) do
		if descendant:IsA("TextLabel") and descendant.Text ~= "" then
			return descendant.Text
		end
	end
	return nil
end

local function raw_has_quest()
	local quest_window = get_quest_window()
	return quest_window ~= nil
		and quest_window.Visible
		and read_text(quest_window:FindFirstChild("Title_1")) ~= nil
end

local function has_quest()
	return raw_has_quest()
end

local function take_quest()
	local quest = get_best_level_quest()
	if not quest then
		return
	end
	local _, humanoid, root = get_character()
	if not root or not quest.position then
		return
	end

	if (quest.position - root.Position).Magnitude <= 8 then
		task.wait(2)
		if humanoid.Health > 0 then
			comm_f:InvokeServer("StartQuest", tostring(quest.quest_name), quest.id)
		end
	else
		move_to(CFrame.new(quest.position) * CFrame.new(0, 4, 2), 8)
	end
end

local normalized_names = {}

local function normalize_mob_name(name)
	local key = tostring(name or "")
	local cached = normalized_names[key]
	if cached then
		return cached
	end
	local normalized = key:gsub("%s*%[Lv%.[^%]]*%]", "")
	normalized = normalized:gsub("%s+Lv%.?%s*%d+", "")
	normalized = normalized:match("^%s*(.-)%s*$")
	normalized = string.lower(normalized)
	normalized_names[key] = normalized
	return normalized
end

local function is_mob_alive(mob)
	return mob
		and mob.Parent
		and mob:FindFirstChild("HumanoidRootPart")
		and mob:FindFirstChildOfClass("Humanoid")
		and mob.Humanoid.Health > 0
end

local enemies_folder
local enemies_cache = EMPTY
local enemies_cache_time = 0

local function get_enemies()
	local now = os.clock()
	if now - enemies_cache_time >= 0.1 then
		enemies_cache_time = now
		if not enemies_folder or not enemies_folder.Parent then
			enemies_folder = workspace:FindFirstChild("Enemies")
		end
		enemies_cache = enemies_folder and enemies_folder:GetChildren() or EMPTY
	end
	return enemies_cache
end

local function find_nearest_enemy(mob_name)
	local _, _, root = get_character()
	if not root then
		return nil
	end

	local wanted_name = normalize_mob_name(mob_name)
	local nearest
	local nearest_distance = math.huge
	for _, mob in ipairs(get_enemies()) do
		if is_mob_alive(mob) and normalize_mob_name(mob.Name) == wanted_name then
			local distance = (mob.HumanoidRootPart.Position - root.Position).Magnitude
			if distance < nearest_distance then
				nearest = mob
				nearest_distance = distance
			end
		end
	end
	return nearest
end

local spawn_points = {}
local known_spawn_points = {}
local spawn_name_cache = setmetatable({}, weak_keys)
local last_spawn_scan = 0

local function spawn_name(part)
	local cached = spawn_name_cache[part]
	if not cached then
		cached = normalize_mob_name(part:GetAttribute("DisplayName") or part.Name)
		spawn_name_cache[part] = cached
	end
	return cached
end

local function add_spawn_point(part)
	if part:IsA("BasePart") and not known_spawn_points[part] then
		known_spawn_points[part] = true
		table.insert(spawn_points, part)
	end
end

local function collect_spawn_points(force)
	local now = os.clock()
	if not force and now - last_spawn_scan < 5 then
		return
	end
	last_spawn_scan = now

	local world_origin = workspace:FindFirstChild("_WorldOrigin")
	local enemy_spawns = world_origin and world_origin:FindFirstChild("EnemySpawns")
	if enemy_spawns then
		for _, part in ipairs(enemy_spawns:GetChildren()) do
			add_spawn_point(part)
		end
	end

	if type(getnilinstances) == "function" then
		local ok, instances = pcall(getnilinstances)
		if ok then
			for _, part in ipairs(instances) do
				if part:IsA("BasePart") and not known_spawn_points[part] then
					local display_name = part:GetAttribute("DisplayName")
					if display_name and tostring(display_name):find("Lv.", 1, true) then
						add_spawn_point(part)
					end
				end
			end
		end
	end
end

collect_spawn_points(true)

local function clear_ignored_spawns()
	for _, part in ipairs(spawn_points) do
		local ignored = part:FindFirstChild("Ignored")
		if ignored then
			ignored:Destroy()
		end
	end
end

local function find_spawn_point(mob_name)
	local wanted_name = normalize_mob_name(mob_name)
	for _, part in ipairs(spawn_points) do
		if spawn_name(part) == wanted_name and not part:FindFirstChild("Ignored") then
			return part
		end
	end
	return nil
end

local function find_closest_spawn_point(mob_name, position)
	local wanted_name = normalize_mob_name(mob_name)
	local nearest
	local nearest_distance = math.huge

	for _, part in ipairs(spawn_points) do
		if spawn_name(part) == wanted_name then
			local distance = (part.Position - position).Magnitude
			if distance < nearest_distance then
				nearest = part
				nearest_distance = distance
			end
		end
	end
	return nearest
end

local function find_weapon(container)
	if not container then
		return nil
	end
	for _, item in ipairs(container:GetChildren()) do
		if item:IsA("Tool") and item.ToolTip == config.weapon then
			return item
		end
	end
	return nil
end

local function equip_selected_weapon()
	local character, humanoid = get_character()
	if not character then
		return nil
	end

	local equipped = character:FindFirstChildOfClass("Tool")
	if equipped and equipped.ToolTip == config.weapon then
		return equipped
	end

	local tool = find_weapon(local_player:FindFirstChild("Backpack")) or find_weapon(character)
	if not tool then
		return nil
	end
	if tool.Parent ~= character then
		humanoid:EquipTool(tool)
	end
	return tool
end

local fruit_click_index = 0
local function use_fruit_m1(target)
	local character, _, root = get_character()
	local target_root = target and target:FindFirstChild("HumanoidRootPart")
	if not character or not root or not target_root then
		return false
	end

	local tool = find_weapon(character)
	if not tool then
		return false
	end

	local delta = target_root.Position - root.Position
	local direction = delta.Magnitude > 0 and delta.Unit or root.CFrame.LookVector
	local left_click = tool:FindFirstChild("LeftClickRemote")
	local remote_function = tool:FindFirstChild("RemoteFunction")
	local remote_event = tool:FindFirstChild("RemoteEvent")

	if not left_click and remote_function then
		if remote_event then
			remote_event:FireServer(target_root.Position)
		end
		remote_function:InvokeServer("TAP")
		return true
	end
	if left_click and tool.Name == "Mammoth-Mammoth" then
		left_click:FireServer(target_root.Position)
		return true
	end
	if left_click then
		fruit_click_index = fruit_click_index % 5 + 1
		left_click:FireServer(direction, fruit_click_index)
		return true
	end
	return false
end

local valid_hit_parts = {
	RightUpperArm = true,
	RightLowerArm = true,
	RightHand = true,
	RightUpperLeg = true,
	RightLowerLeg = true,
	RightFoot = true,
	LeftUpperArm = true,
	LeftLowerArm = true,
	LeftHand = true,
	LeftUpperLeg = true,
	LeftLowerLeg = true,
	LeftFoot = true,
	UpperTorso = true,
	LowerTorso = true,
	Head = true,
}

local blade_hits = {}
local seen_rigs = {}
local attack_hits = {}

local function get_blade_hits(character, radius)
	table.clear(blade_hits)
	local character_root = character:FindFirstChild("HumanoidRootPart")
	if not character_root then
		return blade_hits
	end
	local origin = character_root.Position

	for _, rig in ipairs(get_enemies()) do
		if rig.Parent and rig ~= character then
			local root = rig:FindFirstChild("HumanoidRootPart")
			if root then
				local half_x = root.Size.X / 2
				local reach = 10 + radius + half_x
				local near = (root.Position - origin).Magnitude < reach
				if not near and root.Size.Y > 5 then
					local low = (root.CFrame * CFrame.new(0, -root.Size.Y * 1.5 + 3, 0)).Position
					near = (low - origin).Magnitude < reach
				end
				if near then
					local part_radius = radius + half_x
					for _, part in ipairs(rig:GetChildren()) do
						if part:IsA("BasePart") and (part.Position - origin).Magnitude <= part_radius then
							blade_hits[#blade_hits + 1] = part
						end
					end
				end
			end
		end
	end
	return blade_hits
end

local function attack_radius(radius)
	local character = get_character()
	if not character then
		return nil
	end

	table.clear(attack_hits)
	table.clear(seen_rigs)

	local own_summoner = character:FindFirstChild("Summoner")
	local own_value = own_summoner and own_summoner.Value
	local own_character = own_value and own_value.Character

	for _, part in ipairs(get_blade_hits(character, radius or 80)) do
		if valid_hit_parts[part.Name] then
			local rig = combat_util:GetRigOfHitPart(part)
			if rig and not seen_rigs[rig] and combat_util:IsVulnerable(rig) then
				local summoner = rig:FindFirstChild("Summoner")
				if
					rig ~= character
					and (not own_character or rig ~= own_character)
					and (not summoner or summoner.Value ~= local_player)
				then
					attack_hits[#attack_hits + 1] = { rig, part }
					seen_rigs[rig] = true
				end
			end
		end
	end
	return #attack_hits > 0 and attack_hits or nil
end

local sized_stamp = setmetatable({}, weak_keys)

local function sizepart(mob)
	env.AttackingMob = mob
	if not mob or not mob.Parent then
		return
	end
	local mob_root = mob:FindFirstChild("HumanoidRootPart")
	if not mob_root then
		return
	end
	local now = os.clock()
	if now - (sized_stamp[mob] or 0) < 1 then
		return
	end
	local _, _, root = get_character()
	if root and (root.Position - mob_root.Position).Magnitude <= 50 then
		sized_stamp[mob] = now
		for _, part in ipairs(mob:GetDescendants()) do
			if (part:IsA("Part") or part:IsA("MeshPart")) and part.CanCollide then
				part.CanCollide = false
			end
		end
	end
end

local function attack(target)
	local character, _, root = get_character()
	local target_root = target and target:FindFirstChild("HumanoidRootPart")
	if not character or not root or not target_root then
		return
	end
	if (target_root.Position - root.Position).Magnitude > 70 then
		return
	end

	local stun = character:FindFirstChild("Stun")
	if stun and stun.Value ~= 0 then
		return
	end

	if config.weapon == "Blox Fruit" and use_fruit_m1(target) then
		return
	end

	local hits = attack_radius(30)
	if not hits then
		return
	end
	register_attack:FireServer(0)
	register_hit:FireServer(table.remove(hits, 1)[2], hits)
	table.clear(hits)
end

local other_roots = {}
local other_roots_time = 0

local function another_player_is_near(position)
	local now = os.clock()
	if now - other_roots_time >= 0.5 then
		other_roots_time = now
		table.clear(other_roots)
		for _, player in ipairs(players:GetPlayers()) do
			if player ~= local_player then
				local character = player.Character
				local root = character and character:FindFirstChild("HumanoidRootPart")
				if root then
					other_roots[#other_roots + 1] = root
				end
			end
		end
	end

	for _, root in ipairs(other_roots) do
		if root.Parent and (root.Position - position).Magnitude <= 300 then
			return true
		end
	end
	return false
end

local last_bring = 0
local bring_target
local bring_center
local locked_mobs = {}
local ignored_bring_mobs = {}
local bring_health = {}
local bring_health_changed = {}
local bring_collide_stamp = setmetatable({}, weak_keys)
local bring_candidates = {}

local function bring_mobs(primary)
	local now = os.clock()
	if not config.bring_mob or now - last_bring < 0.2 then
		return
	end
	last_bring = now
	local bring_distance = tonumber(config.bring_distance) or 100

	local primary_root = primary and primary:FindFirstChild("HumanoidRootPart")
	local _, _, player_root = get_character()
	if
		not primary_root
		or not player_root
		or (player_root.Position - primary_root.Position).Magnitude > 50
		or another_player_is_near(primary_root.Position)
		or another_player_is_near(player_root.Position)
	then
		return
	end

	if bring_target ~= primary then
		bring_target = primary
		table.clear(ignored_bring_mobs)
		table.clear(bring_health)
		table.clear(bring_health_changed)
		local spawn = find_closest_spawn_point(primary.Name, primary_root.Position)
		bring_center = spawn and spawn.CFrame or nil
	end
	if not bring_center then
		return
	end

	table.clear(bring_candidates)
	if not ignored_bring_mobs[primary] then
		table.insert(bring_candidates, primary)
	end

	local primary_name = normalize_mob_name(primary.Name)
	for _, mob in ipairs(get_enemies()) do
		if #bring_candidates >= 2 then
			break
		end
		if
			mob ~= primary
			and is_mob_alive(mob)
			and not ignored_bring_mobs[mob]
			and normalize_mob_name(mob.Name) == primary_name
			and (mob.HumanoidRootPart.Position - bring_center.Position).Magnitude <= bring_distance
			and not another_player_is_near(mob.HumanoidRootPart.Position)
		then
			table.insert(bring_candidates, mob)
		end
	end
	if #bring_candidates < 2 then
		return
	end

	for _, mob in ipairs(bring_candidates) do
		local root = mob:FindFirstChild("HumanoidRootPart")
		local humanoid = mob:FindFirstChildOfClass("Humanoid")
		if root and humanoid and humanoid.Health > 0 then
			if another_player_is_near(root.Position) then
				locked_mobs[mob] = nil
				root.CFrame = mob.WorldPivot
				ignored_bring_mobs[mob] = true
				task.wait(0.3)
			else
				local health = humanoid.Health
				if bring_health[mob] ~= health then
					bring_health[mob] = health
					bring_health_changed[mob] = now
				elseif now - (bring_health_changed[mob] or now) >= 2.2 then
					locked_mobs[mob] = nil
					root.CFrame = mob.WorldPivot
					ignored_bring_mobs[mob] = true
				else
					if now - (bring_collide_stamp[mob] or 0) >= 1 then
						bring_collide_stamp[mob] = now
						for _, part in ipairs(mob:GetDescendants()) do
							if part:IsA("BasePart") then
								part.CanCollide = false
							end
						end
					end
					if locked_mobs[mob] then
						root.CFrame = locked_mobs[mob]
					else
						root.CFrame = bring_center * CFrame.new(0, math.random(0, 2), math.random(0, 2))
						locked_mobs[mob] = root.CFrame
					end
					root.AssemblyLinearVelocity = Vector3.zero
					root.AssemblyAngularVelocity = Vector3.zero
				end
			end
		end
	end
end

local current_target
local current_target_cframe
local active_quest_mob

local function reset_farm_state()
	current_target = nil
	current_target_cframe = nil
	active_quest_mob = nil
	table.clear(locked_mobs)
end

connect(run_service.Heartbeat, function()
	if not config.auto_farm then
		return
	end
	for mob, target_cframe in pairs(locked_mobs) do
		if is_mob_alive(mob) then
			local target_root = mob:FindFirstChild("HumanoidRootPart")
			if target_root then
				target_root.CFrame = target_cframe
				target_root.AssemblyLinearVelocity = Vector3.zero
				target_root.AssemblyAngularVelocity = Vector3.zero
			end
		else
			locked_mobs[mob] = nil
		end
	end
end)

local function farm_enemy(target)
	local initial_target_root = target:FindFirstChild("HumanoidRootPart")
	local spawn = initial_target_root and find_closest_spawn_point(target.Name, initial_target_root.Position)
	current_target_cframe = spawn and spawn.CFrame or initial_target_root and initial_target_root.CFrame or nil
	table.clear(locked_mobs)
	if current_target_cframe then
		locked_mobs[target] = current_target_cframe
	end
	current_target = target

	while running and config.auto_farm and is_mob_alive(target) do
		if not raw_has_quest() then
			break
		end
		local _, _, root = get_character()
		local target_root = target:FindFirstChild("HumanoidRootPart")
		if not root or not target_root then
			break
		end

		local x_offset = config.weapon == "Blox Fruit" and -7 or 7
		local target_cframe = current_target_cframe or target_root.CFrame
		local goal = target_cframe * CFrame.new(x_offset, tonumber(config.farm_height) or 20, 0)
		sizepart(target)
		bring_mobs(target)
		env.AimPos = target_cframe
		move_to(goal)
		task.wait()
	end
	if current_target == target then
		current_target = nil
		current_target_cframe = nil
	end
	table.clear(locked_mobs)
	cancel_movement()
	if env.QuestTrainer and env.QuestTrainer.CountKillMob then
		env.QuestTrainer.CountKillMob = env.QuestTrainer.CountKillMob + 1
	end
end

local function attack_tick(target)
	if equip_selected_weapon() then
		attack(target)
	end
end

spawn_thread(function()
	while running do
		local target = current_target
		if config.auto_farm and target and is_mob_alive(target) then
			local ok = pcall(attack_tick, target)
			if not ok then
				task.wait(1)
			end
			task.wait()
		else
			task.wait(0.05)
		end
	end
end)

local function run_farm_step()
	if not get_character() then
		task.wait(0.5)
		return
	end

	if not has_quest() then
		active_quest_mob = nil
		take_quest()
		return
	end
	if not active_quest_mob then
		active_quest_mob = get_current_quest_mob()
	end
	local quest_mob = active_quest_mob
	if not quest_mob then
		local quest = get_best_level_quest()
		quest_mob = quest and quest.mob or ""
	end
	if quest_mob == "" then
		return
	end

	local target = find_nearest_enemy(quest_mob)
	if target then
		farm_enemy(target)
		return
	end

	local spawn = find_spawn_point(quest_mob)
	if not spawn then
		clear_ignored_spawns()
		collect_spawn_points()
		task.wait(0.5)
		return
	end

	Instance.new("IntValue", spawn).Name = "Ignored"
	while running and config.auto_farm do
		local _, _, root = get_character()
		if not root then
			break
		end
		if (spawn.Position - root.Position).Magnitude <= 100 or find_nearest_enemy(quest_mob) then
			break
		end
		move_to(spawn.CFrame * CFrame.new(0, 60, 0))
		task.wait()
	end
	cancel_movement()
	task.wait(1)
end

spawn_thread(function()
	local was_farming = false
	while running do
		if config.auto_farm then
			was_farming = true
			local ok = pcall(run_farm_step)
			if not ok then
				reset_farm_state()
				cancel_movement()
				task.wait(1)
			end
			task.wait()
		else
			if was_farming then
				was_farming = false
				reset_farm_state()
				stop_movement()
				restore_collisions()
			end
			task.wait(0.25)
		end
	end
end)

local function buso_tick()
	local character = get_character()
	if character and not character:FindFirstChild("HasBuso") then
		local has_buso_layer = false
		for _, child in ipairs(character:GetChildren()) do
			if child.Name:find("_BusoLayer1", 1, true) then
				has_buso_layer = true
				break
			end
		end
		if not has_buso_layer then
			comm_f:InvokeServer("Buso")
			task.wait(2)
		end
	end
end

spawn_thread(function()
	while running do
		if config.auto_buso then
			pcall(buso_tick)
		end
		task.wait(1)
	end
end)

spawn_thread(function()
	while running do
		if config.auto_stats then
			local selected_stats = config.selected_stats or {}
			local points = player_data:FindFirstChild("Points")
			local stats = player_data:FindFirstChild("Stats")
			if #selected_stats > 0 and points and points.Value > 0 then
				if stat_index > #selected_stats then
					stat_index = 1
				end
				local stat_name = selected_stats[stat_index]
				local stat = stats and stats:FindFirstChild(stat_name)
				local stat_level = stat and stat:FindFirstChild("Level")
				stat_index = stat_index % #selected_stats + 1

				if stat_level and stat_level.Value < 2800 then
					local amount = math.min(math.max(tonumber(config.stat_amount) or 1, 1), points.Value)
					local ok = pcall(comm_f.InvokeServer, comm_f, "AddPoint", stat_name, amount)
					if not ok then
						task.wait(1)
					end
				end
			elseif #selected_stats == 0 then
				stat_index = 1
			end
			task.wait(0.3)
		else
			stat_index = 1
			task.wait(0.5)
		end
	end
end)

window = fluent:CreateWindow({
	Title = "Free Ware",
	SubTitle = "Blox Fruits | Open-Source",
	TabWidth = 160,
	Size = UDim2.fromOffset(580, 460),
	Acrylic = false,
	Theme = "Dark",
	MinimizeKey = Enum.KeyCode.LeftControl,
})

local main_tab = window:AddTab({ Title = "Main", Icon = "home" })
local level_farming_section = main_tab:AddSection("Level Farming")

level_farming_section:AddDropdown("selected_weapon", {
	Title = "Select Weapon",
	Values = { "Melee", "Sword", "Blox Fruit" },
	Multi = false,
	Default = "Melee",
	Callback = function(value)
		config.weapon = value or "Melee"
		save_ui_config()
	end,
})

level_farming_section:AddToggle("auto_farm_level", {
	Title = "Auto Farm Level",
	Default = false,
	Callback = function(value)
		config.auto_farm = value
		if value then
			apply_simulation_radius()
		else
			reset_farm_state()
			stop_movement()
			restore_collisions()
		end
		save_ui_config()
	end,
})

local stats_tab = window:AddTab({ Title = "Stats", Icon = "bar-chart-3" })
local auto_apply_stats_section = stats_tab:AddSection("Auto Apply Stats")

auto_apply_stats_section:AddDropdown("selected_stats", {
	Title = "Select Stats",
	Values = stat_order,
	Multi = true,
	Default = { "Melee" },
	Callback = function(value)
		local selected_lookup = {}
		for stat_name, selected in pairs(value or {}) do
			if selected then
				selected_lookup[stat_name] = true
			end
		end
		config.selected_stats = {}
		for _, stat_name in ipairs(stat_order) do
			if selected_lookup[stat_name] then
				table.insert(config.selected_stats, stat_name)
			end
		end
		stat_index = 1
		save_ui_config()
	end,
})

auto_apply_stats_section:AddSlider("stat_amount", {
	Title = "Stat Amount",
	Default = 1,
	Min = 1,
	Max = 100,
	Rounding = 0,
	Callback = function(value)
		config.stat_amount = value
		save_ui_config()
	end,
})

auto_apply_stats_section:AddToggle("auto_stats", {
	Title = "Auto Apply Stats",
	Default = false,
	Callback = function(value)
		config.auto_stats = value
		stat_index = 1
		save_ui_config()
	end,
})

local misc_tab = window:AddTab({ Title = "Misc", Icon = "gift" })
local codes_section = misc_tab:AddSection("Codes")

codes_section:AddButton({
	Title = "Redeem All Codes",
	Callback = function()
		if redeeming_codes then
			return
		end
		redeeming_codes = true
		task.spawn(function()
			local redeem_remote = replicated_storage.Remotes:FindFirstChild("Redeem")
			if not redeem_remote then
				redeeming_codes = false
				return
			end
			for _, code in ipairs(redeem_codes) do
				if not running then
					break
				end
				pcall(redeem_remote.InvokeServer, redeem_remote, code)
				task.wait(0.1)
			end
			redeeming_codes = false
		end)
	end,
})

local settings_tab = window:AddTab({ Title = "Settings", Icon = "settings" })
local combat_section = settings_tab:AddSection("Combat")

combat_section:AddToggle("auto_buso", {
	Title = "Auto Haki",
	Default = true,
	Callback = function(value)
		config.auto_buso = value
		save_ui_config()
	end,
})

combat_section:AddToggle("bring_mob", {
	Title = "Bring Mob",
	Default = true,
	Callback = function(value)
		config.bring_mob = value
		save_ui_config()
	end,
})

combat_section:AddSlider("bring_distance", {
	Title = "Bring Distance",
	Default = 100,
	Min = 25,
	Max = 150,
	Rounding = 0,
	Callback = function(value)
		config.bring_distance = value
		save_ui_config()
	end,
})

local movement_section = settings_tab:AddSection("Movement")

movement_section:AddSlider("farm_height", {
	Title = "Farm Height",
	Default = 20,
	Min = 5,
	Max = 50,
	Rounding = 0,
	Callback = function(value)
		config.farm_height = value
		save_ui_config()
	end,
})

movement_section:AddSlider("tween_speed", {
	Title = "Tween Speed",
	Default = 300,
	Min = 50,
	Max = 600,
	Rounding = 0,
	Callback = function(value)
		config.tween_speed = value
		save_ui_config()
	end,
})

save_manager:SetLibrary(fluent)
interface_manager:SetLibrary(fluent)
save_manager:IgnoreThemeSettings()
save_manager:SetIgnoreIndexes({})
interface_manager:SetFolder("Free Ware")
save_manager:SetFolder("Free Ware/BloxFruits")
interface_manager:BuildInterfaceSection(settings_tab)
window:SelectTab(1)

task.spawn(function()
	pcall(function()
		save_manager:Load("Default")
	end)
	task.wait(0.5)
	ui_ready = true
	save_ui_config()
end)