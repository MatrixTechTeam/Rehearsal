-- Fake demo data for Rehearsal (synthetic only; resets both tables).
-- customers: 10 'inactive' (400 orders each) + 5 'closed' (no orders) = 15 customers, 4,000 orders.
-- Deleting a customer cascades to its orders.
drop table if exists orders;
drop table if exists customers;

create table customers (
  id serial primary key,
  status text not null
);

create table orders (
  id serial primary key,
  status text not null,
  customer_id integer references customers(id) on delete cascade
);

insert into customers (status) select 'inactive' from generate_series(1, 10);
insert into customers (status) select 'closed' from generate_series(1, 5);

insert into orders (status, customer_id)
select 'open', c.id
from customers c cross join generate_series(1, 400) as n
where c.status = 'inactive';
