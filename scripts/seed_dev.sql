-- =============================================================================
-- Seed de desenvolvimento — itens de exemplo para exercitar o servico-estoque
-- (o contrato gRPC não expõe criação de item; em dev os itens entram por aqui).
--
-- Multi-tenant (Sprint 4 / issue #50): duas barracas independentes.
--   Barraca 01 - Carlos & Edu : aaaaaaaa-1111-1111-1111-111111111111
--   Barraca 02 - Luan         : bbbbbbbb-2222-2222-2222-222222222222
-- Os IDs são os mesmos de `frontend-pwa/js/mock_backend.js` e de
-- `servico-estoque/app/tenancy.py`.
--
-- Uso:
--   docker exec -i <container_postgres> psql -U postgres -d estoque_db \
--       < scripts/seed_dev.sql
--
-- É idempotente: pode rodar quantas vezes quiser (ON CONFLICT DO UPDATE).
-- O último item da Barraca 01 tem estoque 1 de propósito: é o caso da
-- demonstração de concorrência (duas reservas simultâneas do "último item").
-- =============================================================================

DELETE FROM cotas_terminais
WHERE item_id IN (
    '11111111-1111-1111-1111-111111111111',
    '22222222-2222-2222-2222-222222222222',
    '33333333-3333-3333-3333-333333333333',
    '44444444-4444-4444-4444-444444444444',
    '55555555-5555-5555-5555-555555555555',
    '66666666-6666-6666-6666-666666666666'
);

INSERT INTO itens (id, barraca_id, nome, descricao, preco, quantidade_disponivel, quantidade_reservada)
VALUES
    ('11111111-1111-1111-1111-111111111111', 'aaaaaaaa-1111-1111-1111-111111111111', 'Coxinha',
     'Salgado de frango assado', 5.50, 10, 0),
    ('22222222-2222-2222-2222-222222222222', 'aaaaaaaa-1111-1111-1111-111111111111', 'Pastel de carne',
     'Pastel frito na hora', 7.00, 5, 0),
    ('33333333-3333-3333-3333-333333333333', 'aaaaaaaa-1111-1111-1111-111111111111', 'Refrigerante lata',
     'Lata 350ml gelada', 6.00, 20, 0),
    ('44444444-4444-4444-4444-444444444444', 'aaaaaaaa-1111-1111-1111-111111111111', 'Água mineral',
     'Garrafa 500ml — estoque unitário para o teste de concorrência', 3.00, 1, 0),
    -- Barraca 02 — estoque totalmente independente da Barraca 01.
    ('55555555-5555-5555-5555-555555555555', 'bbbbbbbb-2222-2222-2222-222222222222', 'Cachorro quente',
     'Completo na chapa', 10.00, 18, 0),
    ('66666666-6666-6666-6666-666666666666', 'bbbbbbbb-2222-2222-2222-222222222222', 'Suco natural',
     'Copo 400ml', 6.50, 12, 0)
ON CONFLICT (id) DO UPDATE SET
    barraca_id = EXCLUDED.barraca_id,
    quantidade_disponivel = EXCLUDED.quantidade_disponivel,
    quantidade_reservada = EXCLUDED.quantidade_reservada,
    preco = EXCLUDED.preco;
