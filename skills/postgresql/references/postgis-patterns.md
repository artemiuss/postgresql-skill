# Spatial Data with PostGIS

Storing locations, areas and routes, and querying them by distance,
containment and nearest neighbour with index support. Examples use an
e-scooter fleet in a city. Related: [indexes-constraints.md](indexes-constraints.md),
[performance-tuning.md](performance-tuning.md).

## Decisions

| Question | Default | Alternative |
|---|---|---|
| Column type | `geography(<type>, 4326)` for data spread over a region or the globe: distances and areas in meters on the spheroid | `geometry(<type>, <local SRID>)` for a single city or country in a projected system, or when you need functions that only exist for geometry |
| Coordinate order | Longitude first: `ST_MakePoint(lon, lat)` | |
| Constrain the column | Typed: `geography(Point, 4326)`, `geometry(Polygon, 25833)` | Untyped `geometry` only for mixed content |
| Index | GiST on every spatial column you filter or sort by | SP-GiST for many points; BRIN for huge, spatially sorted, append-only point tables |
| "Within N meters" | `ST_DWithin` | Never `ST_Distance(...) < N` in `WHERE` (no index) |
| "N nearest" | `ORDER BY col <-> point LIMIT n` | |
| "Is the point inside the area" | `ST_Covers(area, point)` (boundary counts as inside; works for geography) | `ST_Contains` excludes points exactly on the boundary; geometry only |

## Setup

```sql
CREATE EXTENSION IF NOT EXISTS postgis;      -- installs into public
SELECT postgis_full_version();

-- Spatial reference systems: EPSG codes ship in spatial_ref_sys
SELECT srid, auth_name, left(srtext, 60) AS definition
FROM spatial_ref_sys WHERE srid IN (4326, 3857, 25833);
```

Raster, topology and the US TIGER geocoder are separate extensions
(`postgis_raster`, `postgis_topology`, `postgis_tiger_geocoder`); install
them only when used. A custom reference system goes into `spatial_ref_sys`
with an unused SRID no greater than 998999.

Routines with a pinned `search_path` must include the schema PostGIS lives
in (usually `public`), or schema-qualify its functions, because the types,
functions and operators are found by name.

## Tables

```sql
CREATE TABLE data.city_zones (
    id        bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    name      text NOT NULL,
    kind      text NOT NULL CHECK (kind IN ('parking', 'slow', 'no_ride')),
    max_kmh   smallint,
    area      geography(Polygon, 4326) NOT NULL
);

CREATE TABLE data.scooters (
    id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    serial_no   text NOT NULL UNIQUE,
    battery_pct smallint NOT NULL CHECK (battery_pct BETWEEN 0 AND 100),
    -- devices report plain coordinates; the point is derived from them
    lon         double precision NOT NULL CHECK (lon BETWEEN -180 AND 180),
    lat         double precision NOT NULL CHECK (lat BETWEEN -90 AND 90),
    position    geography(Point, 4326)
                GENERATED ALWAYS AS (ST_SetSRID(ST_MakePoint(lon, lat), 4326)::geography) STORED,
    reported_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE data.trips (
    id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    scooter_id  bigint NOT NULL REFERENCES data.scooters (id),
    started_at  timestamptz NOT NULL,
    route       geography(LineString, 4326) NOT NULL
);

CREATE INDEX city_zones_area_idx ON data.city_zones USING gist (area);
CREATE INDEX scooters_position_idx ON data.scooters USING gist (position);
CREATE INDEX trips_route_idx ON data.trips USING gist (route);

-- Sample data around Berlin-Mitte
INSERT INTO data.city_zones (name, kind, max_kmh, area) VALUES
    ('Museum Island', 'no_ride', NULL,
     'SRID=4326;POLYGON((13.393 52.516,13.404 52.516,13.404 52.522,13.393 52.522,13.393 52.516))'),
    ('Alexanderplatz', 'slow', 6,
     'SRID=4326;POLYGON((13.408 52.519,13.416 52.519,13.416 52.524,13.408 52.524,13.408 52.519))'),
    ('Hackescher Markt bay', 'parking', NULL,
     'SRID=4326;POLYGON((13.401 52.522,13.403 52.522,13.403 52.523,13.401 52.523,13.401 52.522))');

INSERT INTO data.scooters (serial_no, battery_pct, lon, lat)
SELECT 'SC-' || g, 10 + (g * 37) % 90,
       13.38 + (g % 40) * 0.001, 52.510 + (g / 40) * 0.001
FROM generate_series(0, 799) AS g;

INSERT INTO data.trips (scooter_id, started_at, route) VALUES
    (1, '2025-06-03 08:10+00',
     'SRID=4326;LINESTRING(13.380 52.510,13.395 52.518,13.410 52.521,13.414 52.523)');
```

Keep geometries valid: invalid polygons (self-intersections, wrong ring
order) give wrong answers or errors. Check with `ST_IsValid` /
`ST_IsValidReason`, repair with `ST_MakeValid`, and consider a
`CHECK (ST_IsValid(area::geometry))` for user-drawn shapes.

## Queries

### Within a Distance

```sql
-- Charged scooters within 300 m of a rider; ST_DWithin uses the GiST index
SELECT serial_no, battery_pct,
       round(ST_Distance(position, 'SRID=4326;POINT(13.401 52.519)'::geography)) AS meters
FROM data.scooters
WHERE ST_DWithin(position, 'SRID=4326;POINT(13.401 52.519)'::geography, 300)
  AND battery_pct >= 30
ORDER BY meters;
```

`ST_Distance` in `SELECT` is fine; in `WHERE` it forces a full scan. For
geography, distances are meters; for geometry, they are in the units of the
SRID (degrees for 4326, which is meaningless as a distance).

### Nearest Neighbours

```sql
-- Five nearest scooters, whatever the distance: index-ordered KNN scan
SELECT serial_no,
       round(position <-> 'SRID=4326;POINT(13.401 52.519)'::geography) AS meters
FROM data.scooters
ORDER BY position <-> 'SRID=4326;POINT(13.401 52.519)'::geography
LIMIT 5;

-- Nearest parking bay for each of several scooters
SELECT s.serial_no, bay.name, round(bay.meters) AS meters
FROM data.scooters s
CROSS JOIN LATERAL (
    SELECT z.name, z.area <-> s.position AS meters
    FROM data.city_zones z
    WHERE z.kind = 'parking'
    ORDER BY z.area <-> s.position
    LIMIT 1
) bay
WHERE s.id <= 3;
```

The `<->` operator only uses the index in `ORDER BY` with `LIMIT`. Add a
`ST_DWithin` filter as well if "nothing nearby" should return no rows.

### Point in Area

```sql
-- Which zone rules apply where a scooter stands?
SELECT s.serial_no, z.name, z.kind, z.max_kmh
FROM data.scooters s
JOIN data.city_zones z ON ST_Covers(z.area, s.position)
ORDER BY s.serial_no
LIMIT 10;

-- Scooters per zone
SELECT z.name, count(s.id) AS scooters
FROM data.city_zones z
LEFT JOIN data.scooters s ON ST_Covers(z.area, s.position)
GROUP BY z.name;
```

`ST_Covers`, `ST_Intersects` and `ST_DWithin` include an index-assisted
bounding-box check (`&&`); there is no need to add one by hand. Casting the
column (`area::geometry`) or wrapping it in `ST_Transform` in a filter hides
it from the index: transform the constant side instead.

### Routes

```sql
-- Trip length in meters, and the zones the route crossed
SELECT t.id,
       round(ST_Length(t.route)) AS meters,
       array_agg(z.name ORDER BY z.name) FILTER (WHERE z.id IS NOT NULL) AS crossed_zones
FROM data.trips t
LEFT JOIN data.city_zones z ON ST_Intersects(z.area, t.route)
GROUP BY t.id, t.route;

-- Position halfway along the route (geometry functions; cast back for meters)
SELECT ST_AsText(ST_LineInterpolatePoint(route::geometry, 0.5)) AS midpoint
FROM data.trips WHERE id = 1;
```

## Output for Maps

```sql
-- GeoJSON feature collection for a web map
SELECT jsonb_build_object(
    'type', 'FeatureCollection',
    'features', jsonb_agg(jsonb_build_object(
        'type', 'Feature',
        'geometry', ST_AsGeoJSON(area, 6)::jsonb,
        'properties', jsonb_build_object('name', name, 'kind', kind, 'max_kmh', max_kmh))))
FROM data.city_zones;

-- One Mapbox Vector Tile (z/x/y) of scooter positions
SELECT ST_AsMVT(tile, 'scooters')
FROM (
    SELECT serial_no, battery_pct,
           ST_AsMVTGeom(ST_Transform(position::geometry, 3857), ST_TileEnvelope(14, 8802, 5373)) AS geom
    FROM data.scooters
    WHERE ST_Intersects(position, ST_Transform(ST_TileEnvelope(14, 8802, 5373), 4326)::geography)
) tile;
```

## Analysis Functions

```sql
-- Density clusters of parked scooters: chains of points at most 120 m apart,
-- at least 5 per cluster.
-- ST_ClusterDBSCAN is a window function on geometry; eps is in the SRID's units,
-- so project to a metric system first (25833: ETRS89 / UTM 33N)
SELECT cluster_id, count(*) AS scooters
FROM (
    SELECT ST_ClusterDBSCAN(ST_Transform(position::geometry, 25833), eps => 120, minpoints => 5)
               OVER () AS cluster_id
    FROM data.scooters
) c
WHERE cluster_id IS NOT NULL
GROUP BY cluster_id
ORDER BY scooters DESC
LIMIT 5;

-- Service area: 250 m around every parking bay, merged
SELECT round(ST_Area(ST_Union(ST_Buffer(area, 250)::geometry)::geography)) AS m2
FROM data.city_zones
WHERE kind = 'parking';
```

## Performance

- **Large polygons** (countries, coastlines) make every containment test
  expensive. Store a subdivided copy (`ST_Subdivide(geom, 256)` into a
  side table, one row per piece) and query that; each piece has a small
  bounding box and few vertices.
- **Simplify for display**, not for analysis:
  `ST_SimplifyPreserveTopology` keeps polygons valid, plain `ST_Simplify`
  may collapse or break them.
- **Physical order**: `CLUSTER table USING gist_index` packs nearby rows into
  the same pages, which helps range-heavy workloads; it rewrites the table
  under `ACCESS EXCLUSIVE` and is not maintained for new rows.
- **Statistics**: run `ANALYZE` after loading; spatial selectivity
  estimates come from the column statistics.
- **Geography vs geometry speed**: spheroid math is slower. For heavy
  analysis inside one region, a projected `geometry` column (or an
  expression index on `ST_Transform(...)`) can be much faster.

```sql
EXPLAIN (COSTS OFF)
SELECT serial_no FROM data.scooters
WHERE ST_DWithin(position, 'SRID=4326;POINT(13.401 52.519)'::geography, 300);
```
