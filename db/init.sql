CREATE TABLE IF NOT EXISTS employees (
    employee_id VARCHAR(16) PRIMARY KEY,
    full_name VARCHAR(100) NOT NULL,
    department VARCHAR(64) NOT NULL,
    role VARCHAR(64) NOT NULL,
    email VARCHAR(120) NOT NULL,
    phone VARCHAR(32) NOT NULL,
    hire_date DATE NOT NULL
);

CREATE TABLE IF NOT EXISTS leave_balances (
    employee_id VARCHAR(16) PRIMARY KEY REFERENCES employees(employee_id),
    annual_leave_total INT NOT NULL DEFAULT 20,
    annual_leave_used INT NOT NULL DEFAULT 0,
    sick_leave_total INT NOT NULL DEFAULT 10,
    sick_leave_used INT NOT NULL DEFAULT 0,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS it_assets (
    asset_id VARCHAR(32) PRIMARY KEY,
    employee_id VARCHAR(16) REFERENCES employees(employee_id),
    device_type VARCHAR(64) NOT NULL,
    model VARCHAR(100) NOT NULL,
    serial_number VARCHAR(64) NOT NULL,
    assigned_date DATE NOT NULL,
    status VARCHAR(32) NOT NULL DEFAULT 'active'
);

CREATE TABLE IF NOT EXISTS tickets (
    ticket_id VARCHAR(32) PRIMARY KEY,
    employee_id VARCHAR(16),
    category VARCHAR(16) NOT NULL,
    subject VARCHAR(200) NOT NULL,
    description TEXT NOT NULL,
    priority VARCHAR(16) NOT NULL DEFAULT 'medium',
    status VARCHAR(32) NOT NULL DEFAULT 'open',
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS conversations (
    conversation_id VARCHAR(64) PRIMARY KEY,
    employee_id VARCHAR(16) NOT NULL DEFAULT '',
    title VARCHAR(120) NOT NULL DEFAULT 'New conversation',
    is_voice BOOLEAN NOT NULL DEFAULT FALSE,
    active_topic VARCHAR(160) NOT NULL DEFAULT '',
    active_section VARCHAR(160) NOT NULL DEFAULT '',
    offered_options JSONB NOT NULL DEFAULT '[]'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS conversation_messages (
    id BIGSERIAL PRIMARY KEY,
    conversation_id VARCHAR(64) NOT NULL REFERENCES conversations(conversation_id) ON DELETE CASCADE,
    role VARCHAR(16) NOT NULL,
    text TEXT NOT NULL,
    metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS demo_sessions (
    token VARCHAR(128) PRIMARY KEY,
    employee_id VARCHAR(16) NOT NULL REFERENCES employees(employee_id) ON DELETE CASCADE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    expires_at TIMESTAMPTZ NOT NULL DEFAULT (NOW() + INTERVAL '30 days')
);

CREATE INDEX IF NOT EXISTS idx_conv_messages_conv_id
    ON conversation_messages(conversation_id, id);

CREATE INDEX IF NOT EXISTS idx_conv_employee_id
    ON conversations(employee_id, updated_at DESC);

CREATE TABLE IF NOT EXISTS flowcharts (
    flowchart_id VARCHAR(32) PRIMARY KEY,
    owner_id VARCHAR(16) NOT NULL DEFAULT '',
    conversation_id VARCHAR(64) NOT NULL DEFAULT '',
    title VARCHAR(160) NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    category VARCHAR(32) NOT NULL DEFAULT 'Process',
    status VARCHAR(16) NOT NULL DEFAULT 'draft',
    version INT NOT NULL DEFAULT 1,
    published_version INT NOT NULL DEFAULT 0,
    published_snapshot_json JSONB NOT NULL DEFAULT '{}'::jsonb,
    source_hashes_json JSONB NOT NULL DEFAULT '{}'::jsonb,
    narration_json JSONB NOT NULL DEFAULT '{}'::jsonb,
    graph_json JSONB NOT NULL DEFAULT '{"nodes":[],"edges":[]}'::jsonb,
    tests_json JSONB NOT NULL DEFAULT '[]'::jsonb,
    plan_json JSONB NOT NULL DEFAULT '{}'::jsonb,
    mermaid_code TEXT NOT NULL DEFAULT '',
    source_policy VARCHAR(160) NOT NULL DEFAULT '',
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS flowchart_versions (
    id BIGSERIAL PRIMARY KEY,
    flowchart_id VARCHAR(32) NOT NULL REFERENCES flowcharts(flowchart_id) ON DELETE CASCADE,
    version INT NOT NULL,
    actor VARCHAR(16) NOT NULL DEFAULT 'user',
    summary VARCHAR(240) NOT NULL DEFAULT '',
    ops_json JSONB NOT NULL DEFAULT '[]'::jsonb,
    token_usage_json JSONB NOT NULL DEFAULT '{}'::jsonb,
    graph_json JSONB NOT NULL DEFAULT '{"nodes":[],"edges":[]}'::jsonb,
    tests_json JSONB NOT NULL DEFAULT '[]'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_flowchart_versions_fid
    ON flowchart_versions(flowchart_id, version DESC);

CREATE INDEX IF NOT EXISTS idx_flowcharts_conv_id
    ON flowcharts(conversation_id, updated_at DESC);

INSERT INTO employees (employee_id, full_name, department, role, email, phone, hire_date) VALUES
('E101', 'Aarav Sharma', 'Engineering', 'Senior Backend Engineer', 'aarav.sharma@company.com', '+91-9876543210', '2022-03-15'),
('E102', 'Priya Nair', 'Product', 'Product Manager', 'priya.nair@company.com', '+91-9811223344', '2023-06-01'),
('E103', 'Rohan Verma', 'Design', 'UX Designer', 'rohan.verma@company.com', '+91-9988776655', '2024-01-10'),
('E104', 'Sneha Patel', 'IT', 'Systems Administrator', 'sneha.patel@company.com', '+91-9765432109', '2021-11-20')
ON CONFLICT (employee_id) DO NOTHING;

INSERT INTO leave_balances (employee_id, annual_leave_total, annual_leave_used, sick_leave_total, sick_leave_used) VALUES
('E101', 20, 6, 10, 2),
('E102', 20, 8, 10, 1),
('E103', 20, 3, 10, 0),
('E104', 20, 12, 10, 4)
ON CONFLICT (employee_id) DO NOTHING;

INSERT INTO it_assets (asset_id, employee_id, device_type, model, serial_number, assigned_date, status) VALUES
('AST-001', 'E101', 'Laptop', 'MacBook Pro 16 M3', 'SN-MBP-10192', '2022-03-15', 'active'),
('AST-002', 'E102', 'Laptop', 'Dell XPS 15', 'SN-DXP-88321', '2023-06-01', 'active'),
('AST-003', 'E103', 'Laptop', 'MacBook Air M2', 'SN-MBA-44109', '2024-01-10', 'active'),
('AST-004', 'E104', 'Workstation', 'ThinkPad P16', 'SN-TPD-77210', '2021-11-20', 'active')
ON CONFLICT (asset_id) DO NOTHING;

INSERT INTO tickets (ticket_id, employee_id, category, subject, description, priority, status) VALUES
('TKT-101', 'E101', 'IT', 'VPN disconnects intermittently on macOS', 'GlobalProtect VPN drops every 20 minutes when working from home on MacBook Pro 16 M3.', 'high', 'open'),
('TKT-102', 'E102', 'HR', 'Confirm carry-over leave eligibility', 'Please confirm how many of my unused annual leave days will carry over to next year.', 'medium', 'in_progress')
ON CONFLICT (ticket_id) DO NOTHING;
