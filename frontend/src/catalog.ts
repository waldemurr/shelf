/**
 * Static filter values mirrored from the seed data (data/categories.csv and
 * data/seed_suppliers.csv). There is no /categories endpoint yet, so the UI
 * ships these lists until the backend exposes one.
 *
 * The API matches suppliers by Category.name_en OR name_ru (see
 * backend/app/api/routers/suppliers.py), so we send the EN name as the filter
 * value and localize only the label.
 */

export type CategoryOption = { value: string; ru: string; en: string };

export const CATEGORIES: CategoryOption[] = [
  { value: "Ingredients", ru: "Ингредиенты", en: "Ingredients" },
  { value: "Dairy", ru: "Молочные продукты", en: "Dairy" },
  { value: "Meat", ru: "Мясо", en: "Meat" },
  { value: "Fish", ru: "Рыба", en: "Fish" },
  { value: "Vegetables", ru: "Овощи", en: "Vegetables" },
  { value: "Grains", ru: "Зерно", en: "Grains" },
  { value: "Packaging", ru: "Упаковка", en: "Packaging" },
  { value: "Finished Goods", ru: "Готовая продукция", en: "Finished Goods" },
  { value: "Spices", ru: "Специи", en: "Spices" },
  { value: "Oils", ru: "Масла", en: "Oils" },
  { value: "Poultry", ru: "Птица", en: "Poultry" },
  { value: "Eggs", ru: "Яйца", en: "Eggs" },
  { value: "Fruits", ru: "Фрукты и ягоды", en: "Fruits" },
  { value: "Beverages", ru: "Напитки", en: "Beverages" },
  { value: "Bakery", ru: "Хлебобулочные изделия", en: "Bakery" },
  { value: "Confectionery", ru: "Кондитерские изделия", en: "Confectionery" },
  { value: "Frozen Foods", ru: "Заморозка", en: "Frozen Foods" },
  { value: "Canned Goods", ru: "Консервы", en: "Canned Goods" },
];

/** Regions present in the seed corpus; the input stays free-text. */
export const REGIONS: string[] = [
  "Алматы",
  "Астана",
  "Брестская область",
  "Брянская область",
  "Витебская область",
  "Владимирская область",
  "Вологодская область",
  "Гомельская область",
  "Гродненская область",
  "Минск",
  "Минская область",
  "Москва",
  "Нижегородская область",
  "Омская область",
  "Пермский край",
  "Псковская область",
  "Республика Башкортостан",
  "Самарская область",
  "Санкт-Петербург",
  "Ставропольский край",
  "Тверская область",
  "Удмуртская Республика",
  "Челябинская область",
  "Шымкент",
];
